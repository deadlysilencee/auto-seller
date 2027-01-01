"""The queue that lists items for sale, one after another."""
import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass

import aiohttp
import discord

from core.display import Display
from core.roblox.client import AccountError, RobloxError
from core.webhooks import send_webhook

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


class ListingQueue:
    def __init__(self, seller):
        self.seller = seller
        self.listings = {}  # By item ID, also those that are finished.
        self.total_sold = 0
        self.tasks = set()
        self._lock = asyncio.Lock()

    @property
    def queued_count(self):
        return sum(listing.queued for listing in self.listings.values())

    @property
    def pending_count(self):
        return sum(listing.pending for listing in self.listings.values())

    def add(self, item, report):
        listing = self.listings[item.id] = Listing()
        self._track(self._list_in_background(item, listing, report))

    async def list_now(self, item):
        """List the item and wait for it. Leaving the program stops the wait, but not the copy being listed."""
        listing = self.listings[item.id] = Listing()
        task = self._track(self._list_item(item, listing))
        try:
            await asyncio.shield(task)
        except (ValueError, RobloxError) as error:
            listing.error = str(error)
            raise
        finally:
            if task.done():
                listing.pending = False

    def cancel(self, item):
        """Cancel a queued listing, or stop a running one after the current copy. Return False if neither applies."""
        listing = self.listings.get(item.id)
        if not listing or not listing.pending or listing.cancelled:
            return False
        listing.cancelled = True
        if not listing.started:
            listing.pending = False
            Display.info(f"{item.name}: listing cancelled")
        return True

    def stop(self, reason=None):
        """Cancel every listing that has not started. Return how many there were."""
        queued = [listing for listing in self.listings.values() if listing.queued]
        for listing in queued:
            listing.cancelled, listing.pending, listing.error = True, False, reason
        if queued:
            Display.info(f"Removed {len(queued)} items from the queue. They stay unlisted")
        return len(queued)

    def cancel_all(self):
        """Empty the queue and stop the running listing after its current copy."""
        self.stop()
        for item in self.seller.items:
            self.cancel(item)

    def _track(self, work):
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def _list_in_background(self, item, listing, report):
        try:
            await self._list_item(item, listing)
        except (ValueError, RobloxError) as error:
            listing.error = str(error)
            if isinstance(error, AccountError):
                self.stop(f"the queue stopped at {item.name}")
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

    async def _list_item(self, item, listing):
        try:
            await self._list_copies(item, listing)
        finally:
            # The next item in the queue does not wait for this message.
            if listing.count and self.seller.sale_webhook:
                await self.send_sale_webhook(item, listing.count)

    async def _list_copies(self, item, listing):
        async with self._lock:
            if listing.cancelled:
                return
            listing.started = True
            async with aclosing(item.sell_collectibles(
                keep_copy=self.seller.keep_copy, keep_serials=self.seller.keep_serials,
                skip_on_sale=self.seller.skip_on_sale, skip_if_cheapest=self.seller.skip_if_cheapest,
                cancelled=lambda: listing.cancelled,
            )) as copies:
                async for copy in copies:
                    self.total_sold += 1
                    listing.count += 1
                    Display.success(f"Listed {item.name} ({copy.instance_id}) for {item.price_to_sell} Robux")
            if listing.cancelled:
                return
            if self.seller.save_progress and item.eligible_copies(self.seller.keep_copy, self.seller.keep_serials):
                self.seller.seen.add(item.id)

    async def send_sale_webhook(self, item, count):
        embed = discord.Embed(title="Item listed for resale", url=item.link,
                              description=f"{item.name} · {count} copies at {item.price_to_sell} Robux each")
        message = {"content": self.seller.user_to_ping, "embeds": [embed.to_dict()]}
        try:
            await send_webhook(self.seller.sale_webhook_url, message)
        except (aiohttp.ClientError, RuntimeError, asyncio.TimeoutError) as error:
            Display.error(f"Listing notification failed ({type(error).__name__})")
