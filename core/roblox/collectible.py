"""One copy of a limited item."""
from dataclasses import dataclass
from typing import Optional


@dataclass
class Collectible:
    item_id: str
    instance_id: str
    product_id: Optional[str]
    serial: Optional[int]
    on_sale: bool
    sale_price: Optional[int]
    held: bool

    async def _set_listing(self, auth, on_sale, price=None):
        payload = {"collectibleProductId": self.product_id, "isOnSale": on_sale,
                   "sellerId": auth.user_id, "sellerType": "User"}
        if on_sale:
            payload["price"] = price
        await auth.request(
            "PATCH",
            f"https://apis.roblox.com/marketplace-sales/v1/item/{self.item_id}/instance/{self.instance_id}/resale",
            json=payload,
        )
        self.on_sale = on_sale
        self.sale_price = price

    async def sell(self, price, auth):
        if self.held or not self.product_id or not isinstance(price, int) or price <= 0:
            raise ValueError("This copy or price is ineligible for listing")
        await self._set_listing(auth, True, price)

    async def take_off_sale(self, auth):
        await self._set_listing(auth, False)
