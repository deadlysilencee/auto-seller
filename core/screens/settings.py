"""The settings screen of the console. Every change goes to config.json at once."""
import os
from functools import partial

from core.console import NumberField, Option, TextField
from core.constants import WEBHOOK_PATTERN
from core.display import Display
from core.roblox.client import RobloxError
from core.screens.setup import check_ids, page, split_ids
from core.webhooks import is_webhook_exists

NO_LIMIT = 999_999_999
ORDERS = {"name": "by name", "creator": "by creator", "price": "by original price"}


def check_webhook(text):
    return "" if WEBHOOK_PATTERN.fullmatch(text) else "paste a Discord webhook address"


class SettingsScreen:
    def __init__(self, seller):
        self.seller = seller
        # The menu recognizes an option by its value, so these must stay the same objects.
        self._switches = {name: partial(self._switch, path, name) for name, path in (
            ("skip_on_sale", ("Auto_Sell", "Skip_OnSale")),
            ("skip_if_cheapest", ("Auto_Sell", "Skip_If_Cheapest")),
            ("save_progress", ("Auto_Sell", "Save_Progress")),
            ("presence_enabled", ("Discord_Rich_Presence",)),
        )}

    @property
    def console(self):
        return self.seller.console

    @property
    def saved(self):
        return self.seller.saved_settings

    def _save(self, *path, value):
        self.seller.save_settings({path: value})

    def _switch(self, path, name):
        try:
            self._save(*path, value=not getattr(self.saved, name))
        except (OSError, ValueError) as error:
            Display.error(f"Could not save the setting: {error}")

    def _options(self):
        saved, seller = self.saved, self.seller
        unit = "%" if saved.under_cut_type == "percent" else " Robux"
        creators, owners = len(saved.creators_blacklist), len(saved.owners_list)

        def row(value, label, state, hint=""):
            return Option(value, f"{label:<34}{state}", hint)

        def switch(name, label, hint=""):
            return row(self._switches[name], label, "on" if getattr(saved, name) else "off", hint)

        return [
            row("cookie", "Roblox account and cookie", seller.auth.user_name or "signed in"),
            row("authenticator", "Authenticator app", "on" if saved.authenticator else "no key"),
            row("mode", "Selling", "by itself" if saved.auto_sell else "asks about every item"),
            row("undercut", "Below the lowest offer", f"{saved.under_cut_amount}{unit}"),
            row("keep_copy", "Copies of each item to keep", saved.keep_copy),
            row("keep_serials", "Keep serials up to", saved.keep_serials or "off"),
            switch("skip_on_sale", "Leave copies already on sale"),
            switch("skip_if_cheapest", "Leave my offer if it is lowest"),
            switch("save_progress", "Hide processed items", "also after a restart"),
            row("order", "Order of items", ORDERS.get(saved.sort_items_by, saved.sort_items_by)),
            row("creators", "Creators never sold", creators or "none"),
            row("discord", "Discord panel", "on" if saved.discord_bot else "off"),
            row("owners", "Who may use the Discord panel", owners or "owner of the bot"),
            row("sale_webhook", "Discord message about a listing", "on" if saved.sale_webhook else "off"),
            row("buy_webhook", "Discord message about a purchase", "on" if saved.buy_webhook else "off"),
            row("ping", "Who to mention in the messages", saved.user_to_ping or "nobody"),
            switch("presence_enabled", "Show the item in Discord status"),
            Option("back", "Back"),
        ]

    async def open(self):
        """Return once the user is done. The seller then knows whether AutoSeller has to start again."""
        view, choice = page("Settings", ("Changes are saved at once.",)), None
        with self.console.screen(view):
            while (choice := await self.console.choose("What do you want to change?", self._options,
                                                       keys={"esc": "back"}, start=choice)) != "back":
                try:
                    await getattr(self, f"_change_{choice}")()
                except (OSError, ValueError, RobloxError) as error:
                    Display.error(str(error) or type(error).__name__)
                if self.seller.restart_requested:
                    return
            if self.seller.needs_restart and await self.console.choose("Some changes need a restart of AutoSeller", [
                Option("now", "Restart now"), Option("later", "Later", "they apply at the next start"),
            ], keys={"esc": "later"}) == "now":
                self.seller.restart_requested = True

    # The account

    async def _change_cookie(self):
        auth = self.seller.auth
        answer = await self.console.choose(f"Roblox cookie of {auth.user_name or auth.user_id}", [
            Option("check", "Check that it works"),
            Option("renew", "Get a fresh cookie from Roblox", "signs out your browser and all other devices"),
            Option("replace", "Paste another cookie", "also to change the account"),
            Option("back", "Back"),
        ], keys={"esc": "back"})
        if answer == "check":
            with self.console.busy("Checking the cookie"):
                account = await auth.cookie_owner(auth.cookie)
            if account:
                Display.success(f"The cookie works. Signed in as {account.get('name') or account['id']}")
            else:
                Display.error("Roblox no longer accepts the cookie. Paste another one")
        elif answer == "renew" and await self.console.choose("Sign out everywhere else and get a fresh cookie?", [
            Option("no", "No"), Option("yes", "Yes, get a fresh cookie", "you sign in again in your browser"),
        ], keys={"esc": "no"}) == "yes":
            with self.console.busy("Getting a fresh cookie"):
                await auth.renew_cookie()
        elif answer == "replace":
            await self._replace_cookie()

    async def _replace_cookie(self):
        seller = self.seller
        if not (found := await seller.setup.ask_cookie("Another Roblox cookie")):
            return
        cookie, account = found
        if account["id"] == seller.auth.user_id:
            seller.auth.use_cookie(cookie)
            return
        name = account.get("name") or account["id"]
        # The saved key belongs to the previous account, so the two change together or not at all.
        key = await seller.setup.ask_authenticator(f"The cookie belongs to another account, {name}. It needs its own key")
        if key:
            seller.save_settings({("Cookie",): cookie, ("Authenticator_2FA", "Secret"): key})
            self._warn_about_environment("ROBLOX_COOKIE", "ROBLOX_AUTHENTICATOR_SECRET")
            Display.success(f"Switching to {name}")
            seller.restart_requested = True

    async def _change_authenticator(self):
        if key := await self.seller.setup.ask_authenticator("Another authenticator key"):
            self._save("Authenticator_2FA", "Secret", value=key)
            self._warn_about_environment("ROBLOX_AUTHENTICATOR_SECRET")
            Display.success("Saved the authenticator key")

    @staticmethod
    def _warn_about_environment(*names):
        for name in names:
            if os.environ.get(name):
                Display.error(f"The environment variable {name} is set, so AutoSeller uses it instead of config.json")

    # Selling

    async def _change_mode(self):
        await self.seller.setup.ask_mode()

    async def _change_undercut(self):
        await self.seller.setup.ask_undercut()

    async def _ask_amount(self, title, label, name, path):
        number = await self.console.ask_number(title, NumberField(label, getattr(self.saved, name), 0, NO_LIMIT))
        if number is not None:
            self._save(*path, value=number)

    async def _change_keep_copy(self):
        await self._ask_amount("How many copies of each item should never be sold?", "Copies", "keep_copy",
                               ("Auto_Sell", "Keep_Copy"))

    async def _change_keep_serials(self):
        await self._ask_amount("Keep copies with a serial number up to this one. 0 turns it off", "Serial",
                               "keep_serials", ("Auto_Sell", "Keep_Serials"))

    async def _change_order(self):
        order = await self.console.choose(
            "In which order should items come?", [Option(value, label.capitalize()) for value, label in ORDERS.items()],
            keys={"esc": None}, start=self.saved.sort_items_by)
        if order:
            self._save("Auto_Sell", "Sort_Items_By", value=order)

    async def _change_creators(self):
        text = await self.console.ask_text("IDs of creators whose items are never sold", TextField(
            "IDs", ", ".join(map(str, self.saved.creators_blacklist)), check=check_ids))
        if text is not None:
            self._save("Auto_Sell", "Creators_Blacklist", value=split_ids(text))

    # Discord

    async def _ask_switch(self, title, enabled, stored):
        """Return "on", "off", "new" for another address or token, or "back"."""
        if not stored:
            return "new"
        return await self.console.choose(title, [
            Option("off", "Turn off") if enabled else Option("on", "Turn on"),
            Option("new", "Enter another one"), Option("back", "Back")], keys={"esc": "back"})

    async def _change_discord(self):
        answer = await self._ask_switch("Discord panel", self.saved.discord_bot, self.saved.bot_token)
        if answer == "new":
            await self.seller.setup.ask_bot()
        elif answer != "back":
            self._save("Discord_Bot", "Enabled", value=answer == "on")

    async def _change_owners(self):
        await self.seller.setup.ask_owners()

    async def _change_webhook(self, title, group, enabled, url):
        answer = await self._ask_switch(title, enabled, url)
        if answer == "new":
            url = await self.console.ask_text("The address of a Discord webhook (channel settings, Integrations)",
                                              TextField("Webhook", secret=True, check=check_webhook))
        if answer == "back" or url is None:
            return
        if answer != "off":
            with self.console.busy("Checking the webhook with Discord"):
                if not await is_webhook_exists(url):
                    raise ValueError("Discord does not know this webhook")
        self.seller.save_settings({("Webhook", group, "Url"): url, ("Webhook", group, "Enabled"): answer != "off"})

    async def _change_sale_webhook(self):
        await self._change_webhook("Message about a listing", "OnSale", self.saved.sale_webhook, self.saved.sale_webhook_url)

    async def _change_buy_webhook(self):
        await self._change_webhook("Message about a purchase", "OnBuy", self.saved.buy_webhook, self.saved.buy_webhook_url)

    async def _change_ping(self):
        text = await self.console.ask_text("Discord user ID to mention, or empty for nobody", TextField(
            "ID", self.saved.user_to_ping.strip("<@>"),
            check=lambda text: "" if not text or text.isdecimal() else "type a numeric ID"))
        if text is not None:
            self._save("Webhook", "User_To_Ping", value=int(text or 0))
