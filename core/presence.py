"""The current item in the user's Discord status."""
import asyncio

from pypresence import AioPresence
from pypresence.exceptions import PyPresenceException

from core.constants import PRESENCE_BOT_ID, URL_REPOSITORY
from core.display import Display


class Presence:
    def __init__(self, seller):
        self.seller = seller
        self.client = None
        self._lock = asyncio.Lock()
        self._shown = None

    async def connect(self):
        try:
            self.client = AioPresence(PRESENCE_BOT_ID)
            await asyncio.wait_for(self.client.connect(), timeout=5)
            await self.update()
        except (OSError, PyPresenceException, asyncio.TimeoutError):
            self.client = None
            Display.info("Discord Rich Presence unavailable. Continuing in console.")

    async def update(self):
        async with self._lock:
            item = self.seller.current
            # Several items may have passed while the previous update was on its way.
            if self.client is None or self._shown is item:
                return
            self._shown = item
            try:
                await self.client.update(
                    state=f"Item {self.seller.current_index + 1} of {self.seller.inventory.shown_total}",
                    details=f"Selling {item.name}", large_image=item.thumbnail,
                    buttons=[{"url": item.link, "label": "Selling Item"},
                             {"url": URL_REPOSITORY, "label": "AutoSeller"}],
                    start=int(self.seller.inventory.opened_at.timestamp()),
                )
            except (OSError, PyPresenceException, asyncio.TimeoutError):
                self.client = None
                Display.info("Discord Rich Presence disconnected")
