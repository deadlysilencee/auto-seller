import asyncio
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from core.config import ConfigFile
from core.console import ConsoleExit, TextField
from core.roblox.authenticator import Authenticator
from core.roblox.client import AccountError, RobloxError
from core.screens.setup import check_cookie, check_key, clean_cookie
from core.seller import AutoSeller
from main import ROOT
from tests.test_console import FakeConsole
from tests.test_marketplace import SECRET
from tests.test_selling import Market

COOKIE, OTHER, DEAD = (f"_|WARNING:-DO-NOT-SHARE-THIS.|_{name * 20}" for name in ("GOOD", "OTHER", "DEAD"))
OTHER_SECRET = "JBSW Y3DP EHPK 3PXP JBSW Y3DP EHPK 3PXP"
WEBHOOK = "https://discord.com/api/webhooks/1/token"


class AccountMarket(Market):
    """Adds sign-in and two-step settings to the fake Roblox."""
    accounts = {COOKIE: {"id": 42, "name": "seller"}, OTHER: {"id": 7, "name": "second"}}

    def __init__(self):
        super().__init__(count=3)
        self.authenticator = [True]
        self.offline = 0
        self.calls = []

    async def request(self, method, url, cookie=None, **options):
        self.calls.append(url)
        if url.endswith("/authenticated"):
            if self.offline:
                self.offline -= 1
                raise RobloxError("offline")
            cookie = cookie or self.seller.auth.cookie
            if cookie not in self.accounts:
                raise AccountError("Roblox rejected the cookie")
            return self.accounts[cookie]
        if url.endswith("/configuration"):
            enabled = self.authenticator.pop(0) if len(self.authenticator) > 1 else self.authenticator[0]
            return {"methods": [{"mediaType": "Authenticator", "enabled": enabled}]}
        if url.endswith("/transactions"):
            return {"data": [{"created": "2026-12-31T10:00:00Z", "currency": {"amount": 70}, "agent": {"name": "Buyer"},
                              "details": {"id": 1, "name": "Hat 1", "type": "Asset"}}]}
        return await super().request(method, url, **options)


class SetupCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settle = patch("core.console.live.SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)
        # Tests must not show up in the Discord client of whoever runs them.
        presence = patch("core.presence.AioPresence", side_effect=OSError)
        presence.start()
        self.addCleanup(presence.stop)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"
        self.market = AccountMarket()

    def paste(self, text):
        """Copy the text and press Ctrl+V."""
        def event():
            self.console.terminal.clipboard = lambda: text
            return "paste"
        return event

    def make(self, *events, config=None):
        if config is not None:
            self.path.write_text(json.dumps(config), encoding="utf-8")
        self.console = FakeConsole(*events)
        self.console.terminal.clipboard = lambda: ""
        file = ConfigFile(self.path, ROOT / "config.example.json")
        self.seller = self.market.seller = AutoSeller(file.load(), set(), set(), self.console, file)
        self.seller.auth.request = self.market.request
        self.addAsyncCleanup(self.seller.auth.close_session)
        return self.seller

    async def run_program(self):
        with redirect_stdout(io.StringIO()) as printed:
            try:
                async with asyncio.timeout(8):
                    with self.console.session():
                        return await self.seller.start()
            finally:
                self.printed = printed.getvalue()
                self.screen = "".join(self.console.output)

    @property
    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


EXIT = (*["down"] * 9, "enter")  # The last option of a menu. The arrow stops there.
READY = {"Cookie": COOKIE, "Authenticator_2FA": {"Secret": SECRET}, "Auto_Sell": {"Under_Cut": {"Type": "robux", "Value": 1}}}


class FirstStartTests(SetupCase):
    async def test_everything_is_asked_in_the_console(self):
        self.make(self.paste(f'".ROBLOSECURITY={COOKIE}; other=1"\n'), "enter",
                  self.paste(SECRET), "enter", "enter",  # the key, then "the codes match"
                  "enter", "down", "down", "enter", "enter",  # ask about every item, 1 Robux below, no Discord
                  *EXIT)  # the item menu: Exit
        self.assertFalse(self.path.exists())
        self.assertFalse(await self.run_program())
        saved = self.saved
        self.assertEqual((saved["Cookie"], saved["Authenticator_2FA"]), (COOKIE, {"Secret": SECRET}))
        self.assertIs(saved["Auto_Sell"]["Ask_Before_Sell"], True)
        self.assertEqual(saved["Auto_Sell"]["Under_Cut"], {"Type": "robux", "Value": 1})
        self.assertFalse(saved["Discord_Bot"]["Enabled"])
        self.assertIn("Sell for 100", self.screen)
        for step in range(1, 6):
            self.assertIn(f"Step {step} of 5", self.screen)
        for secret in (COOKIE, SECRET, COOKIE[-20:]):
            self.assertNotIn(secret, self.screen + self.printed)

    async def test_rejected_cookie_and_wrong_key_are_asked_again(self):
        self.market.offline = 1
        self.make(self.paste(COOKIE), "enter", self.paste(DEAD), "enter", self.paste(COOKIE), "enter",
                  self.paste("123456"), "enter", "esc", self.paste(SECRET), "enter", "down", "enter",
                  self.paste(SECRET), "enter", "enter", "enter", "enter", "enter", *EXIT)
        await self.run_program()
        for text in ("Could not check the cookie", "Roblox rejected this cookie", "not a whole setup key", "did not match"):
            self.assertIn(text, self.screen)
        self.assertEqual(self.saved["Cookie"], COOKIE)

    async def test_leaving_keeps_finished_steps(self):
        self.make(self.paste(COOKIE), "enter", "esc", "esc", "down", "enter")
        with self.assertRaises(ConsoleExit):
            await self.run_program()
        self.assertEqual((self.saved["Cookie"], self.saved["Authenticator_2FA"]["Secret"]), (COOKIE, ""))
        self.assertFalse(any("/inventory" in url for url in self.market.calls))

    async def test_only_the_missing_key_is_asked_later(self):
        self.make(self.paste(SECRET), "enter", "enter", *EXIT, config={**READY, "Authenticator_2FA": {"Secret": "1"}})
        await self.run_program()
        self.assertEqual(self.saved["Authenticator_2FA"]["Secret"], SECRET)
        self.assertNotIn("Step", self.screen)

    async def test_account_without_the_app_cannot_start(self):
        self.market.authenticator = [False, False, True]
        self.make("enter", "enter", *EXIT, config=READY)
        await self.run_program()
        self.assertIn("Authenticator App is off for this Roblox account", self.screen)
        calls = self.market.calls
        self.assertLess(calls.index(next(url for url in calls if url.endswith("/inventory"))), len(calls))
        self.assertEqual(sum(url.endswith("/configuration") for url in calls), 3)
        self.market.authenticator = [False]
        self.market.calls.clear()
        self.make(*EXIT, config=READY)
        with self.assertRaises(ConsoleExit):
            await self.run_program()
        self.assertFalse(any("/inventory" in url for url in self.market.calls))

    async def test_broken_setting_opens_the_settings(self):
        config = {**READY, "Webhook": {"OnSale": {"Enabled": True, "Url": "https://example.com"}}}
        self.make("enter", *["down"] * 13, "enter", "enter", "esc", "enter", *EXIT, config=config)
        with patch("core.config.is_webhook_exists", AsyncMock(return_value=False)):
            await self.run_program()
        self.assertIn("Could not verify the OnSale", self.screen)
        self.assertEqual(self.saved["Webhook"]["OnSale"], {"Enabled": False, "Url": "https://example.com"})

    def test_copied_values_are_checked(self):
        self.assertEqual(clean_cookie(f" '.ROBLOSECURITY={COOKIE}' "), COOKIE)
        for text in ("", "short", COOKIE.replace("-", " "), f"{COOKIE}я"):
            self.assertTrue(check_cookie(text), text)
        self.assertFalse(check_cookie(COOKIE))
        for text in ("", "123456", "ABCDEFGH", "not a key!"):
            self.assertTrue(check_key(text), text)
        self.assertFalse(check_key(SECRET))


class SettingsTests(SetupCase):
    async def load(self, *events, config=READY):
        seller = self.make(*events, config=config)
        await seller.auth.fetch_user_info()
        await seller.inventory.open()
        return seller

    async def open(self, name="settings"):
        async with asyncio.timeout(5):
            await self.seller.console_panel._screens[name].open()
        self.screen = "".join(self.console.output)

    async def test_switches_apply_at_once_and_keep_unknown_settings(self):
        seller = await self.load(*["down"] * 6, "enter", "esc", config={**READY, "Mine": {"шляпа": 1}})
        await self.open()
        self.assertTrue(seller.skip_on_sale)
        self.assertTrue(self.saved["Auto_Sell"]["Skip_OnSale"])
        self.assertEqual(self.saved["Mine"], {"шляпа": 1})
        self.assertFalse(seller.restart_requested)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    async def test_new_undercut_changes_suggested_prices_but_not_typed_ones(self):
        seller = await self.load(*["down"] * 3, "enter", "down", "enter", "esc")
        seller.inventory.load_ahead()
        await seller.inventory.ahead_task
        first, second, *_ = seller.items
        self.assertEqual((first.price_to_sell, second.price_to_sell), (100, 100))
        second.price_to_sell = 150
        await self.open()
        self.assertEqual((first.price_to_sell, second.price_to_sell), (95, 150))

    async def test_selling_mode_waits_for_a_restart(self):
        seller = await self.load("down", "down", "enter", "down", "enter", "esc", "enter")
        await self.open()
        self.assertFalse(seller.auto_sell)
        self.assertTrue(seller.restart_requested)
        self.assertIs(self.saved["Auto_Sell"]["Ask_Before_Sell"], False)

    async def test_spent_codes_stay_spent_after_a_change(self):
        seller = await self.load()
        await seller.authenticator.next_code()
        spent = seller.authenticator._used_step
        seller.save_settings({("Auto_Sell", "Keep_Copy"): 1})
        self.assertEqual(seller.auth.authenticator._used_step, spent)
        seller.save_settings({("Authenticator_2FA", "Secret"): OTHER_SECRET})
        self.assertEqual(seller.auth.authenticator.key, Authenticator(OTHER_SECRET).key)

    async def test_account_changes_together_with_its_key(self):
        switch = ("enter", "down", "down", "enter", self.paste(OTHER), "enter")
        seller = await self.load(*switch, "esc", "esc")
        await self.open()
        self.assertEqual((self.saved["Cookie"], self.saved["Authenticator_2FA"]["Secret"]), (COOKIE, SECRET))
        self.assertEqual((seller.auth.cookie, seller.restart_requested), (COOKIE, False))
        seller = await self.load(*switch, self.paste(OTHER_SECRET), "enter", "enter")
        await self.open()
        self.assertEqual((self.saved["Cookie"], self.saved["Authenticator_2FA"]["Secret"]), (OTHER, OTHER_SECRET))
        self.assertEqual((seller.auth.cookie, seller.restart_requested), (COOKIE, True))

    async def test_unknown_webhook_is_not_saved(self):
        for known in (False, True):
            with self.subTest(known=known):
                await self.load(*["down"] * 13, "enter", self.paste(WEBHOOK), "enter", "esc")
                with patch("core.screens.settings.is_webhook_exists", AsyncMock(return_value=known)):
                    await self.open()
                self.assertEqual(self.saved.get("Webhook"), {"OnSale": {"Url": WEBHOOK, "Enabled": True}} if known else None)
                self.assertNotIn(WEBHOOK, self.screen)

    async def test_discord_bot_is_checked_and_turned_on(self):
        token = "t" * 60
        await self.load(*["down"] * 11, "enter", self.paste(token), "enter", self.paste(token), "enter",
                        "4", "2", ",", "7", "enter", "esc", "down", "enter")
        with patch("core.screens.setup.find_bot", AsyncMock(side_effect=[None, "Seller bot"])):
            await self.open()
        self.assertEqual(self.saved["Discord_Bot"], {"Token": token, "Enabled": True, "Prefix": "!", "Owner_IDs": [42, 7]})
        self.assertIn("Discord rejected this token", self.screen)
        self.assertNotIn(token, self.screen)
        self.assertFalse(self.seller.discord_bot)

    async def test_every_setting_opens(self):
        seller = await self.load()
        for option in seller.console_panel._screens["settings"]._options():
            if isinstance(option.value, str) and option.value != "back":
                self.assertTrue(callable(getattr(seller.console_panel._screens["settings"], f"_change_{option.value}")))

    async def test_activity_shows_messages_listings_and_sales(self):
        seller = await self.load("1", "2", "3", "esc")
        self.console.add_event("ERROR", "Something went wrong " * 20)
        await seller.apply_action(seller.current, "sell")
        await self.open("activity")
        for text in ("Something went wrong", "1 copies listed", "Listed 1 copies", "you received 70 Robux", "to Buyer"):
            self.assertIn(text, self.screen)

    async def test_menu_keys_open_the_screens(self):
        self.make("a", "esc", "s", "esc", *EXIT, config=READY)
        self.assertFalse(await self.run_program())
        self.assertIn("Messages of this run", self.screen)
        self.assertIn("What do you want to change?", self.screen)

    async def test_automatic_selling_can_be_switched_off(self):
        self.market.pause.clear()

        def release():
            self.market.pause.set()
            return "enter"
        async def switch_off():
            while not self.seller.queue.listings:
                await asyncio.sleep(0.01)
            self.console.terminal.events += ["s", "down", "down", "enter", "up", "enter", "esc", "enter", release]
        self.make(config={**READY, "Auto_Sell": {"Ask_Before_Sell": False}})
        helper = asyncio.create_task(switch_off())
        self.assertTrue(await self.run_program())
        await helper
        self.assertIs(self.saved["Auto_Sell"]["Ask_Before_Sell"], True)
        self.assertEqual(len(self.market.changes), 1)


class TextFieldTests(SetupCase):
    def test_editing(self):
        field = TextField("Name", "ab", check=lambda text: "" if text else "empty")
        for key in ("c", "backspace", "d", "я"):
            self.assertTrue(field.handle(key))
        self.assertEqual(field.text, "abdя")
        self.assertFalse(field.handle("enter"))
        self.assertTrue(field.handle("esc"))
        self.assertEqual(field.text, "ab")
        self.assertFalse(field.handle("esc"))

    async def test_typed_cookie_is_read_at_once_and_stays_hidden(self):
        self.make()
        characters = list(COOKIE)
        terminal = self.console.terminal
        terminal.read = lambda: characters.pop(0) if characters else None
        field = TextField("Cookie", secret=True)
        task = asyncio.create_task(self.console.ask_text("Cookie", field))
        await asyncio.sleep(0)
        characters[:] = [*COOKIE, "enter"]
        self.assertEqual(await asyncio.wait_for(task, 2), COOKIE)
        self.assertLess(len(self.console.output), 6)
        self.assertNotIn(COOKIE[:10], "".join(self.console.output))
