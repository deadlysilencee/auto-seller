"""One limited item: its copies, offers, prices and listing."""
import asyncio
from datetime import datetime, timedelta

from core.constants import FAILED_IMAGE_URL
from core.display import Display
from core.graphics.chart import read_history
from core.roblox.client import RobloxError
from core.roblox.collectible import Collectible


def define_sale_price(undercut_amount, undercut_type, limit_price, lowest_price):
    if undercut_type in ("robux", "amount"):
        target = lowest_price - undercut_amount
    else:
        target = round(lowest_price * (100 - undercut_amount) / 100)
        if undercut_amount:  # Rounding must not cancel the undercut on cheap items.
            target = min(target, lowest_price - 1)
    return max(1, limit_price, target)


class Item:
    # Listing uses the copies found when the item was loaded, unless that was too long ago.
    copies_lifetime = timedelta(minutes=5)
    offers_lifetime = timedelta(minutes=1)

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
        # Roblox marks its own limiteds as Limited or LimitedUnique, and those of other creators as Collectible.
        self.is_ugc = not {"Limited", "LimitedUnique"}.intersection(details.get("itemRestrictions") or ())
        self.creator_name = details.get("creatorName") or "Unknown"
        creator_path = "groups" if details.get("creatorType") == "Group" else "users"
        self.creator_link = f"https://www.roblox.com/{creator_path}/{details['creatorTargetId']}"
        self.thumbnail = thumbnail or FAILED_IMAGE_URL
        self.auth = auth
        self.price_book = None
        self.collectibles = []
        self.copies_known_at = None
        self.price_floor = None
        self.price_to_sell = None
        self.lowest_resale_price = None
        # The cheapest offers of all sellers in Roblox's order, as (copy ID, price).
        self.offers = []
        self.offers_known_at = None
        self.recent_average_price = None
        self.latest_sale = None
        self.quoted_at = None
        # Daily prices and sales for the chart, or None while they are unknown.
        self.history = None
        # Console lines with the thumbnail: an empty list until it is drawn, None when there is none.
        self.picture = None
        self.picture_started = False

    @property
    def kind(self):
        return "UGC Limited" if self.is_ugc else "Limited"

    async def _find_lowest_offer(self, exact):
        """Return (price, time). The list of offers is exact, and the price book saves requests."""
        if self.price_book and not exact and (offer := await self.price_book.lowest(self.id)):
            return offer
        await self.fetch_offers()
        return self.lowest_resale_price, self.offers_known_at

    async def fetch_offers(self):
        """Load the offers of all sellers. The price to sell stays, because the user may be looking at it."""
        self.offers_known_at = datetime.now()  # Set first, so that a failure is not repeated at once.
        listings = await self.auth.request("GET", f"{self.api_url}/resellers", params={"limit": 100})
        self.offers = [(row.get("collectibleItemInstanceId"), row["price"]) for row in listings["data"]]
        self.lowest_resale_price = min((price for _, price in self.offers), default=None)
        self.quoted_at = self.offers_known_at = datetime.now()

    @property
    def offers_outdated(self):
        return self.offers_known_at is None or datetime.now() - self.offers_known_at > self.offers_lifetime

    def suggest_price(self, undercut_amount, undercut_type):
        """Return the price to offer, or None without other offers to compare with."""
        if not self.lowest_resale_price:
            return None
        if self.own_price is not None and self.own_price <= self.lowest_resale_price:
            # The cheapest offer is already ours, so match it instead of undercutting ourselves.
            return max(self.price_floor, self.own_price)
        return define_sale_price(undercut_amount, undercut_type, self.price_floor, self.lowest_resale_price)

    async def renew_offer(self, undercut_amount, undercut_type):
        """Update the lowest offer only. The price floor and the history hardly change within minutes."""
        self.lowest_resale_price, self.quoted_at = await self._find_lowest_offer(False)
        self.price_to_sell = self.suggest_price(undercut_amount, undercut_type)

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

    @property
    def own_price(self):
        """The price of the cheapest own copy on sale, or None."""
        return min((copy.sale_price for copy in self.copies_on_sale if copy.sale_price), default=None)

    def describe_own_offer(self):
        """Return (text, whether it comes first) for the cheapest own copy on sale, or None without one."""
        price = self.own_price
        if price is None:
            return None
        own = {copy.instance_id: copy.sale_price for copy in self.copies_on_sale}
        shown = f"{'from ' if len(set(own.values())) > 1 else ''}{price:,}"
        place = next((place for place, (copy, offered) in enumerate(self.offers, 1) if own.get(copy) == offered), None)
        if place == 1:
            following = next((offered for copy, offered in self.offers if copy not in own), None)
            return f"{shown} · first, {f'next {following:,}' if following else 'no other offers'}", True
        if place:
            return f"{shown} · #{place}, {self.compare_price(price)}", False
        # Without the list of offers, another seller may have the same price.
        cheapest = self.lowest_resale_price is None or price <= self.lowest_resale_price
        return f"{shown} · {'lowest price' if cheapest else self.compare_price(price)}", cheapest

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
        self.copies_known_at = datetime.now()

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
        # A copy bought meanwhile must not count as the one to keep.
        if keep_copy or self.copies_known_at is None or datetime.now() - self.copies_known_at > self.copies_lifetime:
            await self.fetch_collectibles()
        for copy in self.eligible_copies(keep_copy, keep_serials):
            if cancelled():
                return
            if copy.on_sale and (skip_on_sale or copy.sale_price == self.price_to_sell or
                                 (skip_if_cheapest and copy.sale_price == self.lowest_resale_price)):
                continue
            try:
                await copy.sell(self.price_to_sell, self.auth)
            except RobloxError:
                self.copies_known_at = None  # Look again before the next try.
                raise
            self.offers_known_at = None
            yield copy

    async def take_off_sale(self):
        """Take every own copy off sale, including copies listed earlier or on the website."""
        await self.fetch_collectibles()
        for copy in self.copies_on_sale:
            await copy.take_off_sale(self.auth)
            self.offers_known_at = None
            yield copy
