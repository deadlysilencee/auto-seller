"""The activity screen of the console: what happened in this run, the listings, and the sales on Roblox."""
import textwrap
from datetime import datetime

from core.console import ACCENT, BOLD, DIM, EVENT_MARKS, GREEN, RED, YELLOW, clean, pad
from core.roblox.catalog import get_recent_sales
from core.roblox.client import RobloxError
from core.screens.setup import page

TABS = (("1", "1 Messages"), ("2", "2 Listings"), ("3", "3 Sales on Roblox"))
SALES_SHOWN = 100


def _row(*columns):
    """Make a line of columns from (text, style, width) parts."""
    return [part for text, style, width in columns for part in pad([(text, style)], width)]


class ActivityScreen:
    def __init__(self, seller):
        self.seller = seller

    async def open(self):
        console, tab = self.seller.console, "1"
        with console.screen(page("Activity", ()), messages=False):
            while tab:
                title, lines = await {"1": self._messages, "2": self._listings, "3": self._sales}[tab]()
                keys = {key: key for key, _ in TABS}
                following = keys[str(int(tab) % len(TABS) + 1)]
                previous = keys[str((int(tab) - 2) % len(TABS) + 1)]
                tab = await console.read(title, lines, tabs=TABS, tab=tab, keys={
                    **keys, "tab": following, "right": following, "left": previous})

    async def _messages(self):
        events = getattr(self.seller.console, "events", [])

        def lines(width):
            rows = []
            for when, kind, text, _ in reversed(events):
                mark, style = EVENT_MARKS.get(kind, EVENT_MARKS["INFO"])
                first, *rest = textwrap.wrap(clean(text), max(20, width - 11)) or [""]
                rows += [[(f"{when:%H:%M:%S} ", DIM), (f"{mark} ", style), (first, "")],
                         *([(" " * 11 + part, "")] for part in rest)]
            return rows or [[("Nothing has happened yet", DIM)]]
        return "Messages of this run, newest first", lines

    async def _listings(self):
        seller = self.seller

        def lines(width):
            rows = []
            for asset_id, listing in reversed(seller.queue.listings.items()):
                item = seller.inventory.get(asset_id)
                color = RED if listing.error else YELLOW if listing.cancelled else ACCENT if listing.pending else GREEN
                rows.append(_row((item.name, BOLD, 34), (f"{item.display_value(item.price_to_sell):>11} Robux  ", "", 19),
                                 (listing.summary, color, max(20, width - 53))))
            return rows or [[("No listings in this run", DIM)]]
        return f"Listings of this run · {seller.queue.total_sold} copies listed", lines

    async def _sales(self):
        try:
            with self.seller.console.busy("Loading sales from Roblox"):
                sales = await get_recent_sales(self.seller.auth, SALES_SHOWN)
            rows, total = [], 0
            for sale in sales:
                amount = sale["currency"]["amount"]
                total += amount
                when = datetime.fromisoformat(sale["created"].replace("Z", "+00:00")).astimezone()
                name = (sale.get("details") or {}).get("name") or "Unknown item"
                rows.append(_row((f"{when:%d %b %H:%M}", DIM, 14), (name, BOLD, 36), (f"{amount:>10,} Robux  ", GREEN, 18),
                                 (f"to {(sale.get('agent') or {}).get('name') or 'unknown'}", "", 28)))
        except (RobloxError, LookupError, TypeError, ValueError, AttributeError) as error:
            return "Sales on Roblox", lambda width: [[(f"Could not load the sales: {error or type(error).__name__}", RED)]]
        title = f"Last {len(rows)} sales on Roblox · you received {total:,} Robux" if rows else "Sales on Roblox"
        return title, lambda width: rows or [[("No sales yet", DIM)]]
