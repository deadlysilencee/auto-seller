import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

from aiohttp import web

from core.config import ConfigFile
from core.console import Option
from core.roblox.client import AccountError, Auth, RobloxError
from core.seller import AutoSeller
from discord_bot.visuals.view import ControlPanel
from tests.test_console import FakeConsole

WARNING = "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you.|_"
OLD, NEW, OTHER = (f"{WARNING}CAEaAhAB.{tail}" for tail in ("OLD+/0=", "NEW+/1==", "OTHER"))
ITEM_URL = "https://apis.roblox.com/marketplace-sales/v1/item"


class CookieCase(unittest.IsolatedAsyncioTestCase):
    """Talks to a local server that renews and revokes cookies the way Roblox does."""

    async def asyncSetUp(self):
        settle = patch("core.console.live.SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.accounts = {OLD: 42}
        self.renewals = {}
        self.seen = []
        self.forbidden_path = None
        application = web.Application()
        application.router.add_route("*", "/{path:.*}", self.respond)
        runner = web.AppRunner(application)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.origin = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"
        self.original = ('{\r\n    "Cookie": ' + json.dumps(OLD) + ',\r\n\r\n    "Name": "шляпа",  "List": [1,2]\r\n}\r\n').encode()
        self.path.write_bytes(self.original)

    async def respond(self, request):
        # Read the raw header: the value must arrive exactly as it was issued.
        cookie = request.headers.get("Cookie", "").partition(".ROBLOSECURITY=")[2].partition(";")[0]
        self.seen.append((request.path, cookie))
        account = self.accounts.get(cookie)
        if request.path.endswith("/logoutfromallsessionsandreauthenticate") and account:
            # The old cookie dies before the answer with the new one arrives.
            self.accounts = {NEW: account}
            await asyncio.sleep(0.1)
            self.renewals[cookie] = NEW
        if account is None or request.path == self.forbidden_path:
            response = web.json_response({"errors": [{"message": "Unauthorized"}]}, status=401)
            response.headers["Set-Cookie"] = ".ROBLOSECURITY=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/"
            return response
        response = web.json_response({"id": account})
        if cookie in self.renewals:
            response.headers.add("Set-Cookie", "GuestData=1; path=/")
            response.headers.add("Set-Cookie", f".ROBLOSECURITY={self.renewals[cookie]}; domain=.roblox.com; "
                                               "expires=Fri, 01 Jan 2100 00:00:00 GMT; path=/; secure; HttpOnly")
        return response

    def connect(self, auth):
        send = auth.session.request
        auth.session.request = lambda method, url, **options: send(method, self.origin + urlsplit(url).path, **options)
        self.addAsyncCleanup(auth.close_session)
        return auth

    def make_seller(self, console=None):
        seller = AutoSeller({"Cookie": OLD}, set(), set(), console, config_file=ConfigFile(self.path))
        seller.cookie.check_interval = 0.01
        self.connect(seller.auth)
        return seller


class RenewalTests(CookieCase):
    async def test_renewed_cookie_is_used_and_saved_without_reformatting_the_file(self):
        self.renewals[OLD] = NEW
        self.accounts[NEW] = 42
        auth = self.make_seller().auth
        await auth.fetch_user_info()
        del self.accounts[OLD]
        await auth.request("GET", f"{ITEM_URL}/a")
        self.assertEqual([cookie for _, cookie in self.seen], [OLD, NEW])
        self.assertEqual(self.path.read_bytes(), self.original.replace(OLD.encode(), NEW.encode()))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    async def test_cookie_the_user_has_just_pasted_is_not_overwritten(self):
        self.path.write_text(json.dumps({"Cookie": OTHER}), encoding="utf-8")
        self.renewals[OLD] = NEW
        seller = self.make_seller()
        with patch("core.display.Display.error") as error:
            await seller.auth.fetch_user_info()
        self.assertEqual(seller.auth.cookie, NEW)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"Cookie": OTHER})
        self.assertNotIn(NEW, str(error.call_args))

    async def test_late_reply_does_not_bring_back_an_older_cookie(self):
        auth = self.connect(Auth(NEW))
        auth._accept_cookie(Mock(status=200, cookies={".ROBLOSECURITY": Mock(value=OTHER)}), OLD)
        self.assertEqual(auth.cookie, NEW)


    async def test_fresh_cookie_on_request_does_not_disturb_other_requests(self):
        seller = self.make_seller()
        await seller.auth.fetch_user_info()
        seller.auth.find_cookie = AsyncMock()
        renewal = asyncio.create_task(seller.auth.renew_cookie())
        await asyncio.sleep(0.05)
        self.assertEqual(await asyncio.wait_for(seller.auth.request("GET", f"{ITEM_URL}/a"), 2), {"id": 42})
        await renewal
        seller.auth.find_cookie.assert_not_awaited()
        self.assertEqual(seller.auth.cookie, NEW)
        self.assertEqual(seller.config_file.read_cookie(), NEW)

    async def test_expired_cookie_cannot_be_renewed(self):
        seller = self.make_seller()
        self.accounts = {}
        with self.assertRaisesRegex(AccountError, "rejected"):
            await asyncio.wait_for(seller.auth.renew_cookie(), 2)
        self.assertEqual(seller.config_file.read_cookie(), OLD)


class ExpiryTests(CookieCase):
    async def test_console_asks_for_a_new_cookie_above_the_menu(self):
        for by_file in (False, True):
            with self.subTest(by_file=by_file):
                self.accounts = {OLD: 42}
                self.path.write_bytes(self.original)
                console = FakeConsole()
                console.terminal.clipboard = lambda: OTHER
                seller = self.make_seller(console)
                with console.screen(lambda size: [[("item card", "")]]):
                    menu = asyncio.create_task(console.choose("Menu", [Option("sell", "Sell")]))
                    await seller.auth.fetch_user_info()
                    self.accounts = {NEW: 42, OTHER: 7}
                    request = asyncio.create_task(seller.auth.request("GET", f"{ITEM_URL}/a"))
                    async with asyncio.timeout(5):
                        while "cookie has expired" not in "".join(console._last_lines):
                            await asyncio.sleep(0.01)
                    if by_file:
                        self.path.write_text(json.dumps({"Cookie": NEW}), encoding="utf-8")
                    else:
                        console.terminal.events += ["paste", "enter"]
                        await asyncio.sleep(0.3)
                        self.assertFalse(request.done())  # It was a cookie of another account.
                        console.terminal.clipboard = lambda: NEW
                        console.terminal.events += ["paste", "enter"]
                    self.assertEqual(await asyncio.wait_for(request, 2), {"id": 42})
                    console.draw()
                    self.assertIn("item card", "".join(console._last_lines))
                    self.assertFalse(menu.done())
                    console.terminal.events += ["enter"]
                    self.assertEqual(await asyncio.wait_for(menu, 2), "sell")
                self.assertEqual(seller.config_file.read_cookie(), NEW)
                self.assertEqual(console._prompts, [])
                self.assertNotIn(NEW, "".join(console.output))

    async def test_waits_for_a_working_cookie_of_the_same_account_and_repeats_the_request(self):
        seller = self.make_seller()
        await seller.auth.fetch_user_info()
        self.accounts = {NEW: 42, OTHER: 7}
        requests = [asyncio.create_task(seller.auth.request("GET", f"{ITEM_URL}/{name}")) for name in "ab"]
        async with asyncio.timeout(5):
            while not seller.cookie.expired:
                await asyncio.sleep(0.01)
        self.assertIn("cookie expired", str(seller.console_panel.view(None)))
        for content in ('{"Cookie": "half-sav', json.dumps({"Cookie": "wrong"}), json.dumps({"Cookie": OTHER}),
                        json.dumps({"Cookie": f"  {NEW}\n"})):
            self.assertFalse(any(request.done() for request in requests))
            self.path.write_text(content, encoding="utf-8")
            await asyncio.sleep(0.1)
        self.assertEqual(await asyncio.wait_for(asyncio.gather(*requests), 2), [{"id": 42}, {"id": 42}])
        self.assertEqual(seller.auth.cookie, NEW)
        self.assertFalse(seller.cookie.expired)

    async def test_closing_stops_the_wait(self):
        seller = self.make_seller()
        self.accounts = {}
        request = asyncio.create_task(seller.auth.fetch_user_info())
        await asyncio.sleep(0.05)
        seller.closing = True
        with self.assertRaisesRegex(AccountError, "invalid or expired"):
            await asyncio.wait_for(request, 1)

    async def test_one_refused_endpoint_does_not_mean_the_cookie_expired(self):
        seller = self.make_seller()
        self.forbidden_path = urlsplit(f"{ITEM_URL}/a").path
        with self.assertRaisesRegex(RobloxError, "HTTP 401") as caught:
            await asyncio.wait_for(seller.auth.request("GET", f"{ITEM_URL}/a"), 1)
        self.assertNotIsInstance(caught.exception, AccountError)
        self.assertEqual(seller.auth.cookie, OLD)

    async def test_network_trouble_does_not_reject_the_new_cookie(self):
        auth = self.connect(Auth(OLD))
        auth.find_cookie = AsyncMock(return_value=NEW)
        auth.cookie_owner = AsyncMock(side_effect=[None, RobloxError("timeout"), {"id": 42}])
        with patch("core.roblox.client.asyncio.sleep", new=AsyncMock()):
            self.assertTrue(await auth._replace_cookie(OLD))
        self.assertEqual(auth.find_cookie.await_args.args[0], {OLD})
        self.assertEqual(auth.cookie, NEW)

    async def test_discord_panel_shows_the_expired_cookie(self):
        seller = self.make_seller()
        seller.done, seller.inventory._items, seller.cookie.expired = True, {}, True
        seller.current_index = -1
        panel = ControlPanel(seller, None, SimpleNamespace(author=None))
        panel.index = 0
        self.assertIn("cookie expired", panel.make_embed().fields[0].name)
