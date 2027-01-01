"""Pictures of the items for the console. They are drawn in advance and in the background."""
import asyncio
import logging
import struct
import zlib
from itertools import chain, islice

import aiohttp

from core.graphics.picture import render_aside

# Size in console cells
PICTURE_WIDTH, PICTURE_HEIGHT = 22, 11
logger = logging.getLogger(__name__)


class PictureLoader:
    at_once = 3

    def __init__(self, seller):
        self.seller = seller
        self.tasks = set()

    def load(self):
        """Draw the pictures of the next items in the background, even before their prices are known."""
        for _ in range(self.at_once - len(self.tasks)):
            task = self.seller.run_aside(self._load_pictures())
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _load_pictures(self):
        inventory = self.seller.inventory
        while True:
            # Look again each time, because the user may have moved on.
            upcoming = islice(chain(inventory.items[self.seller.current_index:], inventory.pending), inventory.items_ahead + 1)
            item = next((item for item in upcoming if item.picture == [] and not item.picture_started), None)
            if item is None:
                return
            item.picture_started = True
            await self._load_picture(item)

    async def _load_picture(self, item):
        """Draw the thumbnail for the console. A missing picture never affects selling."""
        try:
            # Thumbnails are public, so this request carries no Roblox cookie.
            async with self.seller.auth.session.get(item.thumbnail) as response:
                response.raise_for_status()
                if (response.content_length or 0) > 1_000_000:
                    raise ValueError("Thumbnail is too large")
                data = await response.read()
            options = self.seller.console.picture_options
            item.picture = await render_aside(data, PICTURE_WIDTH, PICTURE_HEIGHT, **options)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, struct.error, zlib.error) as error:
            logger.info("No picture for %s (%s)", item.name, type(error).__name__)
            item.picture = None
