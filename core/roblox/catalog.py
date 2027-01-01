"""What Roblox tells about the inventory, items, prices and sales."""
import asyncio
from datetime import datetime, timedelta

from core.constants import ITEM_TYPES
from core.roblox.client import Auth, RobloxError


async def get_user_inventory(auth: Auth):
    """Yield the asset IDs of each inventory page."""
    url = f"https://inventory.roblox.com/v2/users/{auth.user_id}/inventory"
    async for page in auth.pages(url, "data", assetTypes=",".join(ITEM_TYPES.values()),
                                 limit=100, sortOrder="Desc"):
        yield [int(asset["assetId"]) for asset in page]


async def get_items_details(asset_ids, auth: Auth):
    details = {}
    for start in range(0, len(asset_ids), 100):
        chunk = asset_ids[start:start + 100]
        body = {"items": [{"itemType": "Asset", "id": asset_id} for asset_id in chunk]}
        result = await auth.request("POST", "https://catalog.roblox.com/v1/catalog/items/details",
                                    json=body)
        for item in result["data"]:
            asset_id = int(item["id"])
            if asset_id in chunk and item.get("itemType", "Asset") == "Asset":
                details[asset_id] = item
    return details


class PriceBook:
    """The lowest offers of many items at once.

    One catalog request covers 100 items. The list of offers needs a request for each item, and Roblox allows only ten
    of those a minute.
    """
    lifetime = timedelta(minutes=1)

    def __init__(self, auth: Auth):
        self.auth = auth
        self._offers = {}
        self._lock = asyncio.Lock()

    def remember(self, details):
        """Keep the offers from catalog details. Items asked for next belong first."""
        for item in details:
            if "lowestResalePrice" in item:
                # A price of 0 means that nobody sells the item.
                self._offers[int(item["id"])] = item["lowestResalePrice"] or None, datetime.now()

    def arrange(self, asset_ids):
        """Put the items in the order they are shown, because the next ones are updated together."""
        offers = self._offers
        self._offers = {asset_id: offers[asset_id] for asset_id in asset_ids if asset_id in offers} | offers

    async def lowest(self, asset_id):
        """Return (price, time), or None if the catalog does not say."""
        async with self._lock:
            if asset_id not in self._offers:
                return None
            if datetime.now() - self._offers[asset_id][1] >= self.lifetime:
                known = list(self._offers)
                position = known.index(asset_id)
                # The items after this one are the next to be shown.
                details = await get_items_details(known[position:position + 100], self.auth)
                if asset_id not in details:
                    return None
                self.remember(details.values())
            return self._offers[asset_id]


async def get_resellable_ids(items, auth: Auth):
    allowed = set()
    for start in range(0, len(items), 30):
        body = {"itemIds": [item["collectibleItemId"] for item in items[start:start + 30]]}
        rows = await auth.request("POST", "https://apis.roblox.com/marketplace-items/v1/items/details",
                                  json=body)
        for row in rows:
            if row.get("resaleRestriction") == 1 and not row.get("errorCode"):
                allowed.add(int(row["itemTargetId"]))
    return allowed


async def get_assets_thumbnails(asset_ids, auth: Auth):
    images = {}
    for start in range(0, len(asset_ids), 100):
        ids = asset_ids[start:start + 100]
        try:
            data = await auth.request("GET", "https://thumbnails.roblox.com/v1/assets", params={
                "assetIds": ",".join(map(str, ids)), "size": "420x420", "format": "Png",
            })
        except RobloxError:
            continue
        for row in data["data"]:
            if row.get("state") == "Completed" and row.get("imageUrl"):
                images[int(row["targetId"])] = row["imageUrl"]
    return images


async def get_recent_sales(auth: Auth, limit=10):
    result = await auth.request("GET", f"https://economy.roblox.com/v2/users/{auth.user_id}/transactions",
                                params={"limit": limit, "transactionType": "Sale",
                                        "itemPricingType": "PaidAndLimited"})
    return result["data"]
