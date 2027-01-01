"""Messages about purchases of the user's items."""
import asyncio
from collections import deque
from datetime import datetime

import aiohttp
import discord

from core.display import Display
from core.roblox.catalog import get_recent_sales
from core.roblox.client import RobloxError
from core.webhooks import send_webhook


class BuyChecker:
    def __init__(self, seller, interval=10):
        self.seller = seller
        self.interval = interval
        self.sent_ids = deque(maxlen=100)

    async def start(self):
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.check_sales()
            # A malformed sale record must not stop the seller, which runs alongside this worker.
            except (RobloxError, aiohttp.ClientError, RuntimeError, asyncio.TimeoutError,
                    LookupError, TypeError, ValueError) as error:
                Display.error(f"Sales notification check failed ({type(error).__name__})")

    async def check_sales(self):
        sales = await get_recent_sales(self.seller.auth)
        for sale in reversed(sales):
            details = sale.get("details") or {}
            if details.get("type") != "Asset":
                continue
            item = self.seller.inventory.get(details["id"])
            created = datetime.fromisoformat(sale["created"].replace("Z", "+00:00"))
            if item is None or created < self.seller.inventory.opened_at:
                continue
            key = sale.get("idHash") or sale.get("id") or (item.id, sale["created"], sale["agent"]["id"])
            if key in self.sent_ids:
                continue
            amount = sale["currency"]["amount"]
            embed = discord.Embed(title="Someone bought your item", url=item.link, timestamp=created,
                                  description=f"{item.name}\nProceeds: {amount} Robux")
            embed.set_thumbnail(url=item.thumbnail)
            buyer = sale["agent"]
            embed.set_author(name=buyer["name"], url=f"https://www.roblox.com/users/{buyer['id']}/profile")
            await send_webhook(self.seller.buy_webhook_url, {
                "content": self.seller.user_to_ping, "embeds": [embed.to_dict()],
            })
            self.sent_ids.append(key)
