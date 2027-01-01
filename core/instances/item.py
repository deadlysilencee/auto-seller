import asyncio
from datetime import datetime

from ..chart import read_history
from ..clients import RobloxError
from ..constants import FAILED_IMAGE_URL
from ..utils import define_sale_price
from ..visuals import Display
from .collectible import Collectible


class Item:
    def __init__(self, details, auth, thumbnail=None):
        self.id = int(details["id"])
        self.item_id = details["collectibleItemId"]
        self.link = f"https://www.roblox.com/catalog/{self.id}"
        self.api_url = f"https://apis.roblox.com/marketplace-sales/v1/item/{self.item_id}"
        self.name = details["name"]
        self.price = details.get("price")
        self.quantity = details.get("totalQuantity")
        unsold = details.get("unitsAvailableForConsumption")
        self.quantity_sold = self.quantity - unsold if self.quantity and unsold is not None else None
        self.creator_name = details.get("creatorName") or "Unknown"
        creator_path = "groups" if details.get("creatorType") == "Group" else "users"
        self.creator_link = f"https://www.roblox.com/{creator_path}/{details['creatorTargetId']}"
        self.thumbnail = thumbnail or FAILED_IMAGE_URL
        self.auth = auth
        self.price_book = None
        self.collectibles = []
        self.price_floor = None
        self.price_to_sell = None
        self.lowest_resale_price = None
        self.recent_average_price = None
        self.latest_sale = None
        self.quoted_at = None
        # Daily prices and sales for the chart, or None while they are unknown.
        self.history = None
        # Console lines with the thumbnail: an empty list while loading, None when there is none.
        self.picture = None

    async def _find_lowest_offer(self, exact):
        """Return (price, time). The list of offers is exact, and the price book saves requests."""
        if self.price_book and not exact and (offer := await self.price_book.lowest(self.id)):
            return offer
        listings = await self.auth.request("GET", f"{self.api_url}/resellers", params={"limit": 10})
        return min((row["price"] for row in listings["data"]), default=None), datetime.now()

    def suggest_price(self, undercut_amount, undercut_type):
        """Return the price to offer, or None without other offers to compare with."""
        if not self.lowest_resale_price:
            return None
        own_price = min((copy.sale_price for copy in self.collectibles if copy.on_sale and copy.sale_price),
                        default=None)
        if own_price is not None and own_price <= self.lowest_resale_price:
            # The cheapest offer is already ours, so match it instead of undercutting ourselves.
            return max(self.price_floor, own_price)
        return define_sale_price(undercut_amount, undercut_type, self.price_floor, self.lowest_resale_price)

    async def prepare(self, undercut_amount, undercut_type, exact=False):
        parameters, offer = await asyncio.gather(
            self.auth.request("GET", f"{self.api_url}/get-resale-parameters"), self._find_lowest_offer(exact))
        floor = parameters.get("priceFloor")
        if type(floor) is not int or floor < 0:
            raise RobloxError(f"Roblox returned no valid resale price floor for {self.name}")
        self.price_floor = max(1, floor)
        self.lowest_resale_price, self.quoted_at = offer
        self.price_to_sell = self.suggest_price(undercut_amount, undercut_type)

        try:
            history = await self.auth.request("GET", f"{self.api_url}/resale-data")
        except RobloxError as error:
            Display.error(str(error))
            return
        self.recent_average_price = history.get("recentAveragePrice")
        self.history = read_history(history)
        self.latest_sale = self.history.prices[-1][1] if self.history.prices else None

    @staticmethod
    def display_value(number):
        return f"{round(number):,}" if number is not None else "N/A"

    def define_lowest_resale_price(self):
        return self.display_value(self.lowest_resale_price)

    def define_recent_average_price(self):
        return self.display_value(self.recent_average_price)

    def define_latest_sale(self):
        return self.display_value(self.latest_sale)

    @property
    def copies_on_sale(self):
        return [copy for copy in self.collectibles if copy.on_sale]

    def price_suggestions(self, undercut_amount, undercut_type):
        """Return (label, price) pairs for quick pricing, highest first and without repeats."""
        suggestions = {}
        if self.lowest_resale_price:
            suggestions["Undercut"] = define_sale_price(undercut_amount, undercut_type,
                                                        self.price_floor or 1, self.lowest_resale_price)
            suggestions["Lowest"] = self.lowest_resale_price
        if self.recent_average_price:
            suggestions["Average"] = round(self.recent_average_price)
        if self.price_floor:
            suggestions["Minimum"] = self.price_floor
        labels = {price: label for label, price in reversed(suggestions.items()) if price >= (self.price_floor or 1)}
        return [(labels[price], price) for price in sorted(labels, reverse=True)]

    def compare_price(self, price):
        """Describe a price relative to the lowest offer."""
        if price is None:
            return "set your own"
        lowest = self.lowest_resale_price
        if lowest is None:
            return "no other offers"
        if price == lowest:
            return "same as lowest"
        return f"{abs(lowest - price):,} {'below' if price < lowest else 'above'} lowest"

    async def fetch_collectibles(self):
        copies = {}
        async for page in self.auth.pages(f"{self.api_url}/resellable-instances", "itemInstances",
                                          ownerType="User", ownerId=self.auth.user_id, limit=100):
            for row in page:
                if row["collectibleItemId"] != self.item_id:
                    raise RobloxError(f"Unexpected collectible in the inventory for {self.name}")
                instance_id = row["collectibleInstanceId"]
                copies[instance_id] = Collectible(
                    self.item_id, instance_id, row.get("collectibleProductId"), row.get("serialNumber"),
                    row["saleState"] == "OnSale", row.get("price"), row["isHeld"],
                )
        self.collectibles = list(copies.values())

    def eligible_copies(self, keep_copy, keep_serials):
        def protected(copy):
            return (copy.held or not copy.product_id or
                    (keep_serials > 0 and (copy.serial is None or copy.serial <= keep_serials)))

        ordered = sorted(self.collectibles,
                         key=lambda copy: (copy.on_sale, not protected(copy), copy.serial or 0, copy.instance_id))
        return [copy for copy in ordered[keep_copy:] if not protected(copy)]

    async def sell_collectibles(self, *, keep_copy, keep_serials, skip_on_sale, skip_if_cheapest,
                                cancelled=lambda: False):
        if self.price_to_sell is None or self.price_to_sell < self.price_floor:
            raise ValueError(f"Enter a price of at least {self.price_floor} Robux")
        await self.fetch_collectibles()
        for copy in self.eligible_copies(keep_copy, keep_serials):
            if cancelled():
                return
            if copy.on_sale and (skip_on_sale or copy.sale_price == self.price_to_sell or
                                 (skip_if_cheapest and copy.sale_price == self.lowest_resale_price)):
                continue
            await copy.sell(self.price_to_sell, self.auth)
            yield copy

    async def take_off_sale(self):
        """Take every own copy off sale, including copies listed earlier or on the website."""
        await self.fetch_collectibles()
        for copy in self.copies_on_sale:
            await copy.take_off_sale(self.auth)
            yield copy
