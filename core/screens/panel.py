"""The console side of manual selling: the item card, its menu and the listing queue."""
import asyncio
from functools import partial

from core.console import ACCENT, BOLD, BUTTON, DIM, GREEN, RED, YELLOW, Click, NumberField, Option, cells, pad
from core.constants import TITLE, VERSION
from core.display import Display
from core.graphics.chart import JUMP, PERIODS, TextChart
from core.pictures import PICTURE_HEIGHT, PICTURE_WIDTH
from core.roblox.client import RobloxError
from core.screens.activity import ActivityScreen
from core.screens.settings import SettingsScreen

# The smallest windows where the picture fits with the menu and messages.
PICTURE_MIN_COLUMNS, PICTURE_MIN_LINES = 78, 30
ROOMY_LINES = 34
CARD_WIDTH = 48
CHART_MIN_WIDTH, CHART_MAX_WIDTH = 36, 98
# Rows for the price line. Around it are four more: the heading, the dates, the sales and the facts.
CHART_MIN_ROWS, CHART_MAX_ROWS = 5, 30
# Typing a price takes one key too few easily, so ask before selling far below the lowest offer.
LOW_PRICE_RATIO = 0.7
KIND_STYLES = {"UGC Limited": "\x1b[1;38;2;255;255;255;48;2;0;105;170m", "Limited": "\x1b[1;38;2;20;20;20;48;2;235;180;50m"}
# Behind the label of the user's own offer.
FIRST, NOT_FIRST = "\x1b[1;38;2;20;20;20;48;2;80;200;100m", "\x1b[1;38;2;20;20;20;48;2;240;150;60m"
PROGRESS_MIN_WIDTH, PROGRESS_MAX_WIDTH = 12, 40
UNKNOWN_WIDTH = 3
# Colours of the progress bar. The last one is dark enough for its empty part, and light enough to read.
LOADED, WAITING = "\x1b[38;2;80;160;235m", "\x1b[38;2;100;100;100m"
SCREEN_KEYS = {"a": "activity", "s": "settings"}


def _beside(left, right, width):
    """Join two blocks of lines. The left one becomes exactly `width` cells wide."""
    height = max(len(left), len(right))
    left, right = ([*block, *[[]] * (height - len(block))] for block in (left, right))
    return [[*pad(a, width), *b] for a, b in zip(left, right)]


def _indent(lines):
    return [[("  ", ""), *line] for line in lines]


class ConsolePanel:
    def __init__(self, seller):
        self.seller = seller
        self.index = None  # None follows the current item, a number is an earlier page
        self.days = PERIODS[0]
        self._field = None
        self._field_item = None
        self._planning = False
        self._refreshing = False
        self._screens = {"activity": ActivityScreen(seller), "settings": SettingsScreen(seller)}

    @property
    def console(self):
        return self.seller.console

    @property
    def page(self):
        return self.seller.last_page if self.index is None else min(self.index, self.seller.last_page)

    @property
    def item(self):
        """The item on the open page, or None while the next one loads and at the end."""
        return self.seller.items[self.page] if self.page <= self.seller.current_index else None

    @property
    def field(self):
        item = self.item
        if self._field is None or self._field_item is not item:
            self._field_item = item
            self._field = NumberField("Price", lambda: item.price_to_sell, item.price_floor or 1,
                                      presets=lambda: self.seller.price_suggestions(item), describe=item.compare_price)
        return self._field

    def _go_back(self):
        self.index = max(0, self.page - 1)

    def _go_forward(self):
        self.index = self.page + 1 if self.page + 1 < self.seller.last_page else None

    def _next_period(self):
        self.days = PERIODS[(PERIODS.index(self.days) + 1) % len(PERIODS)]

    # What is on screen

    def _status(self, item):
        """Describe what happened to the item, as a (text, style) part, or None for a new one."""
        listing = self.seller.queue.listings.get(item.id)
        if listing is None:
            return ("  Blacklisted", YELLOW) if item.id in self.seller.blacklist else None
        color = RED if listing.error else YELLOW if listing.cancelled else ACCENT if listing.pending else GREEN
        return f"  {listing.summary}", color

    def _chart(self, item, width, rows):
        chart = TextChart(item.history, self.days, width, min(CHART_MAX_ROWS, rows))
        pointed = self.console.pointed_column("chart")
        button = (f" {self.days} days (P) ", BUTTON, Click("key", "p"))
        heading = [("━ ", GREEN), ("Average price by day  ", DIM), button]
        lines = [heading, *chart.lines(pointed)]
        if pointed is not None:
            return [*lines, [(chart.describe(pointed), BOLD)]]
        facts = [f"Sold {item.display_value(item.quantity_sold)}"] if item.quantity_sold is not None else []
        facts += [f"Original price {item.display_value(item.price)}"] if item.price is not None else []
        jumps = chart.describe_jumps()
        return [*lines, [(jumps, JUMP), (" · ".join(["", *facts] if jumps else facts), DIM)]]

    def _card(self, item):
        rows = [[(item.name, BOLD)], [(f" {item.kind} ", KIND_STYLES[item.kind]), (f" by {item.creator_name}", DIM)],
                [(item.link, DIM)], []]
        for name, value in (
            ("Lowest offer", item.define_lowest_resale_price()),
            ("Average price (RAP)", item.define_recent_average_price()),
            ("Latest daily price", item.define_latest_sale()),
            ("Minimum price", item.display_value(item.price_floor)),
            ("Owned copies", str(len(item.collectibles))),
        ):
            rows.append([(f"{name:<20}", DIM), (f"{value:>9}", BOLD)])
        if offer := item.describe_own_offer():
            text, first = offer
            count = len(item.copies_on_sale)
            rows.append([(f" Your {f'{count} lots' if count > 1 else 'lot'} ", FIRST if first else NOT_FIRST),
                         (f" {text}", BOLD)])
        else:
            rows.append([(f"{'Your lot':<18}not on sale", DIM)])
        if item.quoted_at:
            rows[4].append((f"  at {item.quoted_at:%H:%M:%S}", DIM))
        return rows

    def _states(self):
        """Count the items of this run by state, in the order of the progress bar, with the name and colour of each.

        Items the user skips or blacklists are not part of the bar, even if listing them failed before.
        """
        seller = self.seller
        done = {item_id: listing for item_id, listing in seller.queue.listings.items() if not listing.pending}
        listed = sum(listing.count > 0 for listing in done.values())
        failed = sum(bool(listing.error) and not listing.count and item_id not in seller.blacklist
                     and item_id not in seller.seen for item_id, listing in done.items())
        left, waiting, queued = seller.left_count, seller.inventory.pending_count, seller.queue.pending_count
        states = ((listed, "listed", GREEN), (queued, "in the queue", ACCENT), (failed, "failed", RED),
                  (left - waiting, "loaded", LOADED), (waiting, "not loaded", WAITING))
        return [state for state in states if state[0] > 0]

    def _progress(self, size, item):
        """Show how far the run has got: a bar with a part for each state, and what the parts mean, in the same order."""
        seller, states = self.seller, self._states()
        place = [(f"Item {self.page + 1} of {seller.inventory.shown_total}", DIM)] if item else []
        left = [(f"{seller.left_count} left", BOLD)]
        legend = [(f"{count} {name}", style) for count, name, style in states]
        loading = [("loading inventory", YELLOW)] if seller.inventory.loading else []
        checked = [(f"loading inventory: {seller.inventory.checked_count:,} checked", YELLOW)] if loading else []
        versions = [[*place, *left, *legend, *checked], [*place, *left, *legend, *loading],
                    [*place, *legend, *loading], [*legend, *loading], legend]
        versions = [[part for entry in version for part in ((" · ", DIM), entry)][1:] for version in versions]
        if size is None:
            return [("  ", ""), *versions[0]]
        # The length depends only on the window. More items make the parts narrower, not the bar longer.
        width = min(PROGRESS_MAX_WIDTH, max(PROGRESS_MIN_WIDTH, size.columns // 4))
        room = size.columns - 5 - width
        text = next((version for version in versions if sum(len(part) for part, _ in version) <= room), legend[:1])
        # The dots stand for the part of the inventory nobody knows yet.
        dots = "·" * (UNKNOWN_WIDTH if loading else 0)
        lengths = self._share([count for count, *_ in states], width - len(dots))
        bar = [("━" * length, style) for length, (_, _, style) in zip(lengths, states)]
        if not bar:  # Everything was skipped.
            bar = [("━" * (width - len(dots)), WAITING)]
        return [("  ", ""), *bar, *([(dots, YELLOW)] if dots else []), ("  ", ""), *text]

    @staticmethod
    def _share(counts, width):
        """Divide the width in proportion to the counts. Even one item gets a cell."""
        lengths = [max(1, count * width // sum(counts)) for count in counts]
        while lengths and (rest := width - sum(lengths)):
            lengths[lengths.index(max(lengths))] += 1 if rest > 0 else -1
        return lengths

    def _layout(self, item, size, header):
        """Place the picture, the facts and the chart next to each other under the header, as the window allows."""
        block = self._card(item)
        if size is None:
            return [*header, [], *_indent(block)]
        chart_room = size.columns - 5 - CARD_WIDTH
        picture = item.picture is not None and size.columns >= PICTURE_MIN_COLUMNS and size.lines >= PICTURE_MIN_LINES
        if item.history:
            # On a medium window the chart matters more for the price than the picture does.
            if chart_room - PICTURE_WIDTH - 3 < CHART_MIN_WIDTH <= chart_room:
                picture = False
            if picture:
                chart_room -= PICTURE_WIDTH + 3
        width = 2 + CARD_WIDTH
        if picture:
            drawing = item.picture or [[(" " * PICTURE_WIDTH, "")]] * PICTURE_HEIGHT
            block = _beside(drawing, block, PICTURE_WIDTH + 3)
            width += PICTURE_WIDTH + 3
        if item.history and chart_room >= CHART_MIN_WIDTH:
            # The chart begins at the top, next to the header, or below the last line that leaves it no room.
            top = max((number for number, line in enumerate(header, 1) if sum(cells(text) for text, *_ in line) > width),
                      default=1)
            # Lines next to the chart cannot give way in low windows, so leave out the blank one there.
            left = [*header[top:], *([[]] if size.lines >= ROOMY_LINES else []), *_indent(block)]
            # As high as the lines on the left, and higher in windows with room to spare.
            rows = 6 if size.lines < PICTURE_MIN_LINES else 7 + max(0, size.lines - 36)
            rows += len(left) - len(block)
            return [*header[:top], *_beside(left, self._chart(item, min(CHART_MAX_WIDTH, chart_room), rows), width + 2)]
        if item.history and chart_room < CHART_MIN_WIDTH and size.columns >= CHART_MIN_WIDTH + 8 \
                and size.lines >= PICTURE_MIN_LINES + CHART_MIN_ROWS + 5:
            rows = CHART_MIN_ROWS + max(0, size.lines - 43)
            block = [*block, [], *self._chart(item, min(CHART_MAX_WIDTH, size.columns - 6), rows)]
        return [*header, [], *_indent(block)]

    def view(self, size):
        """Lines shown above the menu, as (text, style) parts. `size` is None in a plain console."""
        seller = self.seller
        percent = "%" if seller.under_cut_type == "percent" else " Robux"
        buttons = [("   ", ""), (" Activity (A) ", BUTTON, Click("key", "a")), (" ", ""),
                   (" Settings (S) ", BUTTON, Click("key", "s"))] if seller.items and size else []
        account = f"{seller.auth.user_name} · " if seller.auth.user_name else ""
        lines = [[], [("  AutoSeller", ACCENT + BOLD), (f" v{VERSION}", DIM), *buttons],
                 [(f"  {account}Discord {seller.discord_state} · "
                   f"Save progress {'on' if seller.save_progress else 'off'} · "
                   f"Undercut {seller.under_cut_amount}{percent}", DIM)]]
        if seller.cookie.expired:
            lines += [[], [("  ! Roblox cookie expired. Paste a new one into Cookie in config.json and save it", YELLOW)]]
        # Loading in advance may also have to wait, but nobody notices that. Only PATCH requests list items.
        loading = seller.advancing or self._planning or self._refreshing or not seller.items
        if (wait := seller.auth.quota_wait(*(() if loading else ("PATCH",)))) >= 1:
            lines += [[(f"  Roblox allows no more requests for now. Going on by itself in {wait:.0f} s", YELLOW)]]
        if not seller.items:
            return [[], *([(f"  {row}", ACCENT)] for row in TITLE.splitlines()), *lines]
        item = seller.current if seller.auto_sell and not seller.done else self.item
        if item is None or self._planning:
            return [*lines, [], self._progress(size, None)]
        status = self._status(item)
        return [*self._layout(item, size, lines), [],
                *([[status]] if status else []), self._progress(size, item)]

    # What the user can do

    def _menu(self, item):
        seller = self.seller
        if item is not self.item:  # The page has just changed, and this menu is about to close.
            return [Option("wait", "Loading", enabled=False)]
        listing = seller.queue.listings.get(item.id)
        later = [Option("stop", "Stop the queue", f"{seller.queue.queued_count} items stay unlisted")] \
            if seller.queue.queued_count else []
        later.append(Option("quit", "Exit"))
        if listing and listing.pending:
            if listing.cancelled:
                return [Option("wait", "Stopping after this copy", enabled=False), *later]
            return [Option("cancel", "Cancel listing",
                           "stops after the current copy" if listing.started else "it has not started yet"), *later]
        on_sale = len(item.copies_on_sale)
        unlist = [Option("unlist", "Take off sale", f"{on_sale} on sale, all of them")] if on_sale else []
        refresh = Option("refresh", "Refresh prices")
        if listing and listing.completed and listing.count:
            return [*unlist, refresh, *self._screen_options, *later]
        if item.id in seller.blacklist:
            return [Option("unblacklist", "Remove from the blacklist"), *unlist, *self._screen_options, *later]
        field = self.field
        copies = len(item.eligible_copies(seller.keep_copy, seller.keep_serials))
        ready = not field.problem
        again = "Try again" if listing and listing.error else "Sell"
        options = [Option("sell", f"{again} for {field.number:,} Robux" if ready else again,
                          (f"up to {copies} copies" if copies > 1 else "") if ready else field.problem, ready)]
        if not self.console.live:  # The live console has the price field instead.
            options.append(Option("price", "Set price"))
        options += [
            Option("blacklist", "Blacklist", "never offer this item again"),
            Option("skip", "Skip", "hide until you reset progress" if seller.save_progress else ""),
        ]
        if item is seller.current and not seller.done:
            options.append(Option("several", "Sell several items", "check the list before it starts"))
        return [*options, *unlist, refresh, *self._screen_options, *later]

    @property
    def _screen_options(self):
        """Ways to the other screens. The live console has buttons and keys for them above the item."""
        return [] if self.console.live else [Option("activity", "Activity"), Option("settings", "Settings")]

    def _end_menu(self):
        seller = self.seller
        failed = [item for item in seller.items if (entry := seller.queue.listings.get(item.id)) and entry.error]
        pending = seller.queue.pending_count
        options = [Option("finish", "Finish", f"waits for {pending} listings" if pending else "")]
        if failed:
            options.append(Option("retry", "Try failed listings again", f"{len(failed)} items"))
        if seller.queue.queued_count:
            options.append(Option("stop", "Stop the queue", f"{seller.queue.queued_count} items stay unlisted"))
        return [*options, *self._screen_options]

    async def _report(self, item, listing):
        if self.console.live and item is self.item:
            self.seller.look_up_place(item)
        if self.seller.control_panel:
            await self.seller.control_panel.refresh()

    async def _save_price(self, item):
        """Keep the number typed for the item, so that it survives leaving the page."""
        if self._field_item is item and self._field and self._field.edited and not self._field.problem:
            await self.seller.apply_action(item, "price", self._field.number, report=self._report)
        self._field = None

    async def _confirm_exit(self):
        """Ask what to do with unfinished listings. Return "quit", or None to stay."""
        pending = self.seller.queue.pending_count
        if not pending:
            return "quit"
        answer = await self.console.choose(f"{pending} listings are not finished", [
            Option("wait", "Finish them, then exit"),
            Option("drop", "Exit now", "the current copy finishes, the rest stays unlisted"),
            Option("stay", "Keep working"),
        ], keys={"esc": "stay"})
        if answer == "drop":
            self.seller.queue.cancel_all()
        return None if answer == "stay" else "quit"

    async def _sell(self, item):
        number, lowest = self.field.number, item.lowest_resale_price
        if self.console.live and lowest and number < lowest * LOW_PRICE_RATIO:
            if await self.console.choose(f"Sell for {number:,} Robux? The lowest offer is {lowest:,}", [
                Option("no", "No, change the price"), Option("yes", f"Yes, sell for {number:,}")], keys={"esc": "no"},
            ) != "yes":
                return
        await self._save_price(item)
        if await self.seller.apply_action(item, "sell", report=self._report):
            self._after(item)

    def _after(self, item):
        """Go on to the next page once the item is dealt with."""
        if self.index is not None:
            self._go_forward()

    async def _sell_several(self):
        seller = self.seller
        ahead = len(seller.items) - seller.current_index + seller.inventory.pending_count
        limit = min(seller.batch_limit, ahead)
        count = await self.console.ask_number("Sell several items in a row",
                                              NumberField("How many", min(10, limit), 1, limit))
        if count is None:
            return
        self._planning, found, stop = True, 0, asyncio.Event()

        def progress(number):
            nonlocal found
            found = number
        try:
            with self.console.busy(lambda: f"Checking prices: {found} of {count}", stop):
                planned = await seller.plan_batch(count, stop, progress)
            if not planned:
                Display.info("No items with a price to sell. Set a price for each of them by hand")
                return
            await self._confirm_batch([(item, item.price_to_sell) for item in planned])
        finally:
            self._planning = False

    async def _confirm_batch(self, entries):
        chosen = {item.id for item, _ in entries}
        switches = {item.id: partial(chosen.symmetric_difference_update, {item.id}) for item, _ in entries}

        def options():
            kept = [(item, price) for item, price in entries if item.id in chosen]
            copies = {item.id: len(item.eligible_copies(self.seller.keep_copy, self.seller.keep_serials))
                      for item, _ in entries}
            total = sum(price * copies[item.id] for item, price in kept)
            rows = [Option(switches[item.id],
                           f"[{'x' if item.id in chosen else ' '}] {item.name[:36]:<36} {price:>10,}",
                           f"{f'{copies[item.id]} copies, ' if copies[item.id] > 1 else ''}{item.compare_price(price)}")
                    for item, price in entries]
            return [Option("list", f"List {len(kept)} items", f"up to {total:,} Robux before Roblox fees", bool(kept)),
                    Option("cancel", "Cancel"), *rows]

        answer = await self.console.choose("List these items? Enter on an item leaves it out", options,
                                           keys={"esc": "cancel"})
        if answer == "list":
            await self.seller.sell_batch([entry for entry in entries if entry[0].id in chosen], self._report)

    async def _run_choice(self, item, choice):
        seller = self.seller
        if choice == "sell":
            await self._sell(item)
        elif choice == "price":
            number = await self.console.ask_number("New price in Robux", self.field)
            self._field = None
            if number is not None and await seller.apply_action(item, "price", number, report=self._report):
                Display.info(f"{item.name}: your price is now {number:,}")
        elif choice == "several":
            await self._save_price(item)
            await self._sell_several()
        elif choice == "cancel":
            seller.queue.cancel(item)
        elif choice == "stop":
            seller.queue.stop()
        elif choice == "refresh":
            self._refreshing = True
            try:
                with self.console.busy("Checking prices"):
                    await seller.refresh_item(item)
            finally:
                self._refreshing = False
            self._field = None
        elif choice == "unlist":
            with self.console.busy(f"Taking {item.name} off sale"):
                await seller.take_off_sale(item)
        else:
            if await seller.apply_action(item, choice, report=self._report) and choice != "unblacklist":
                self._after(item)

    async def _open_page(self):
        """Show the open page and return the user's choice, or None if the page has changed."""
        seller, changed = self.seller, self.seller.item_changed
        browse = {**SCREEN_KEYS, **({"left": "left"} if self.page > 0 else {})}
        if self.page < seller.last_page:
            browse["right"] = "right"
        if self.item:
            if self.console.live:
                seller.look_up_place(self.item)
            return await self.console.choose(
                f"What do you want to do with {self.item.name}?", lambda item=self.item: self._menu(item), field=self._usable_field,
                keys={**browse, "p": self._next_period}, until=changed if self.index is None else None)
        if seller.done:
            return await self.console.choose("No items left", self._end_menu, keys=browse)
        if seller.advance_error:
            return await self.console.choose(f"Could not load the next item: {seller.advance_error}", [
                Option("reload", "Try again"), Option("quit", "Exit")], keys=browse, until=changed)
        # Usually the next item is ready, so do not let the screen flicker.
        done, _ = await asyncio.wait([seller._advance_task], timeout=0.05)
        if not done:
            with self.console.busy("Loading the next item"):
                await asyncio.wait([seller._advance_task])
        return None

    def _usable_field(self):
        """Return the price field, unless the price of this item can no longer change."""
        if self.item is None:
            return None
        listing = self.seller.queue.listings.get(self.item.id)
        locked = listing and (listing.pending or (listing.completed and listing.count))
        return None if locked or self.item.id in self.seller.blacklist else self.field

    async def _open_screen(self, name):
        """Show another screen. Return True when AutoSeller should start again and the user agrees to stop here."""
        await self._screens[name].open()
        self._field = None
        if self.seller.restart_requested and not await self._confirm_exit():
            self.seller.restart_requested = False
        return self.seller.restart_requested

    async def open_settings(self):
        await self._screens["settings"].open()

    async def run_auto(self, work):
        """Let the user look around while `work` sells everything. Return False if the user stops it."""
        selling, finished = asyncio.create_task(work), asyncio.Event()
        selling.add_done_callback(lambda _: finished.set())
        try:
            while choice := await self.console.choose("Selling by itself", [
                Option("activity", "Activity"), Option("settings", "Settings"),
                Option("quit", "Stop and exit", "the current copy finishes"),
            ], keys={**SCREEN_KEYS, "p": self._next_period}, until=finished):
                if choice == "quit" or await self._open_screen(choice):
                    return False
            await selling
            return True
        finally:
            selling.cancel()
            await asyncio.gather(selling, return_exceptions=True)

    async def nothing_to_sell(self):
        """Offer ways on when no item passes the filters."""
        seller = self.seller
        while True:
            hidden = len(seller.seen) if seller.save_progress else 0
            choice = await self.console.choose("There is nothing to sell now", [
                *([Option("reset", "Show processed items again", f"{hidden} hidden")] if hidden else []),
                Option("reload", "Check again"), Option("activity", "Activity"), Option("settings", "Settings"),
                Option("quit", "Exit")], keys=SCREEN_KEYS)
            if choice in self._screens:
                await self._screens[choice].open()
            elif choice == "reset":
                seller.seen.clear()
            seller.restart_requested |= choice in ("reset", "reload")
            if choice == "quit" or seller.restart_requested:
                return

    async def run(self):
        """Offer items one by one. Return False if the user exits early."""
        while True:
            item = self.item
            choice = await self._open_page()
            if choice in self._screens:
                if await self._open_screen(choice):
                    return False
                continue
            if item is not self.item:  # Discord has moved on, so the choice was made for another item.
                continue
            try:
                if choice == "finish":
                    return True
                if choice == "quit":
                    if await self._confirm_exit():
                        return False
                elif choice in ("left", "right"):
                    if item:
                        await self._save_price(item)
                    self._go_back() if choice == "left" else self._go_forward()
                elif choice == "reload":
                    self.seller.request_panel_advance()
                elif choice == "retry":
                    for failed in self.seller.items:
                        if (listing := self.seller.queue.listings.get(failed.id)) and listing.error:
                            await self.seller.apply_action(failed, "sell", report=self._report)
                elif choice:
                    if item:
                        await self._run_choice(item, choice)
                    else:
                        self.seller.queue.stop()
            except (ValueError, RobloxError) as error:
                Display.error(f"{item.name}: {error}" if item else str(error))
            if choice and self.seller.control_panel:
                await self.seller.control_panel.refresh()
