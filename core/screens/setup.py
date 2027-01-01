"""Step-by-step questions that prepare the account: the cookie, the authenticator and the first settings."""
import asyncio
import textwrap

import aiohttp

from core.console import ACCENT, BOLD, DIM, YELLOW, ConsoleExit, NumberField, Option, TextField
from core.constants import VERSION
from core.display import Display
from core.roblox.authenticator import Authenticator
from core.roblox.client import RobloxError

STEPS = 5
COOKIE_HELP = (
    "1. Open roblox.com in your browser, sign in and press F12.",
    "2. Open the Application tab (Storage in Firefox), then Cookies, then https://www.roblox.com.",
    "3. Copy the whole value of .ROBLOSECURITY and paste it here.",
    "The cookie gives full access to the account. It stays in config.json on this computer.",
)
AUTHENTICATOR_HELP = (
    "Selling needs two-step verification with an authenticator app, such as Google Authenticator.",
    "1. On Roblox, open Settings, then Security, and turn on Authenticator App.",
    "2. Roblox shows a QR code and a setup key. Add it to your app, then paste the key here.",
    "If the app is already on and you have no key, turn it off and on again to get a new one.",
)
TOKEN_HELP = (
    "1. Create an application on discord.com/developers/applications and open its Bot page.",
    "2. Press Reset Token, copy the token and paste it here.",
    "3. On the OAuth2 page, invite the bot to your server with the bot and applications.commands scopes.",
)


def clean_cookie(text):
    """Return the cookie value from what people copy: with its name, quotes or the other cookies after it."""
    return text.strip().strip("\"'").removeprefix(".ROBLOSECURITY=").partition(";")[0].strip()


def check_cookie(text):
    cookie = clean_cookie(text)
    if not cookie:
        return "paste the cookie"
    return "this is not a whole cookie" if len(cookie) < 50 or not cookie.isascii() or " " in cookie else ""


def check_key(text):
    if not text:
        return "paste the setup key"
    try:
        Authenticator(text)
    except ValueError:
        return "this is not a whole setup key"
    return ""


def split_ids(text):
    return [int(part) for part in text.replace(",", " ").split()]


def check_ids(text):
    return "" if text.replace(",", "").replace(" ", "").isdecimal() or not text else "type numeric IDs, with commas"


def page(title, lines, problem=""):
    """Make a screen with a title and an explanation. `lines` may be a function, for text that changes."""
    def view(size):
        width = min(100, size.columns - 4) if size else 100
        shown = [[], [("  AutoSeller", ACCENT + BOLD), (f" v{VERSION}", DIM)], [], [(f"  {title}", BOLD)], []]
        for line in lines() if callable(lines) else lines:
            shown += [[(f"  {part}", "")] for part in textwrap.wrap(line, width)]
        if problem:
            shown += [[], *([(f"  ! {part}", YELLOW)] for part in textwrap.wrap(problem, width))]
        return shown
    return view


async def find_bot(token):
    """Return the name of the Discord bot, or None when Discord rejects the token."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.get("https://discord.com/api/v10/users/@me",
                               headers={"Authorization": f"Bot {token}"}) as response:
            if response.status in (400, 401):
                return None
            response.raise_for_status()
            return (await response.json())["username"]


class Setup:
    def __init__(self, seller):
        self.seller = seller

    @property
    def console(self):
        return self.seller.console

    async def run(self):
        """Ask for what is missing. Without a cookie this is the first start, so go through every step."""
        seller, first = self.seller, not self.seller.auth.cookie
        if first:
            cookie, _ = await self.ask_cookie(f"Step 1 of {STEPS} · Roblox account", cancel="Exit") or self._exit()
            seller.auth.cookie = cookie
            seller.save_settings({("Cookie",): cookie})
        with self.console.busy("Signing in to Roblox"):
            await seller.auth.fetch_user_info()
        Display.success(f"Signed in to Roblox as {seller.auth.user_name or seller.auth.user_id}")
        if not seller.authenticator:
            await self._set_authenticator(f"Step 2 of {STEPS} · Two-step verification" if first
                                          else "Two-step verification is required")
        await self._require_authenticator()
        if first:
            await self._choose_mode()
            await self._choose_undercut()
            await self._choose_discord()
            Display.success("Everything is saved. You can change it later in the settings (S)")

    @staticmethod
    def _exit():
        raise ConsoleExit

    # The account

    async def ask_cookie(self, title, cancel="Cancel"):
        """Return (cookie, account) once Roblox accepts the cookie, or None when cancelled."""
        problem = ""
        while True:
            with self.console.screen(page(title, COOKIE_HELP, problem)):
                text = await self.console.ask_text("Your Roblox cookie", cancel=cancel,
                                                   field=TextField("Cookie", secret=True, check=check_cookie))
                if text is None:
                    return None
                cookie = clean_cookie(text)
                try:
                    with self.console.busy("Checking the cookie with Roblox"):
                        account = await self.seller.auth.cookie_owner(cookie)
                except RobloxError as error:
                    problem = f"Could not check the cookie: {error}. Try again."
                    continue
            if account:
                return cookie, account
            problem = "Roblox rejected this cookie. Copy it again while you are signed in, and do not sign out after that."

    async def ask_new_cookie(self, rejected):
        """Ask for a replacement of an expired cookie. Saving one in config.json works too."""
        saved, found = None, asyncio.Event()

        async def watch_file():
            nonlocal saved
            saved = await self.seller.cookie.watch_file(rejected)
            found.set()

        def check(text):
            return check_cookie(text) or ("Roblox has already rejected it" if clean_cookie(text) in rejected else "")

        watcher = asyncio.create_task(watch_file())
        try:
            with self.console.screen(page("Your Roblox cookie has expired. AutoSeller goes on after you paste a new one",
                                          COOKIE_HELP)):
                text = await self.console.ask_text("New Roblox cookie", until=found, cancel="Exit",
                                                   field=TextField("Cookie", secret=True, check=check))
            if text is None and not found.is_set():
                self.console.leave()
            return clean_cookie(text) if text else saved
        finally:
            watcher.cancel()

    async def ask_authenticator(self, title, cancel="Cancel"):
        """Return a setup key whose codes match the user's app, or None when cancelled."""
        problem = ""
        while True:
            with self.console.screen(page(title, AUTHENTICATOR_HELP, problem)):
                key = await self.console.ask_text("The setup key of your authenticator app", cancel=cancel,
                                                  field=TextField("Setup key", secret=True, check=check_key))
            if key is None:
                return None
            with self.console.screen(page(title, lambda: self._describe_code(Authenticator(key)))):
                answer = await self.console.choose("Does your authenticator app show the same code?", [
                    Option("yes", "Yes, the codes match"), Option("no", "No, enter the key again")], keys={"esc": "no"})
            if answer == "yes":
                return key
            problem = ("The codes did not match. Use the key of this Roblox account, and turn on automatic time in the "
                       "settings of this computer and of your phone.")

    @staticmethod
    def _describe_code(authenticator):
        code, left = authenticator.current
        return (f"The code is now {code[:3]} {code[3:]}, for {left} more seconds.",
                "Compare it with your app. If Roblox is asking for a code to finish turning the app on, enter this one.")

    async def _set_authenticator(self, title):
        key = await self.ask_authenticator(title, cancel="Exit") or self._exit()
        self.seller.save_settings({("Authenticator_2FA", "Secret"): key})

    async def _require_authenticator(self):
        """Go on only when the account itself uses an authenticator app."""
        seller = self.seller
        while seller.authenticator:
            with self.console.busy("Checking two-step verification"):
                enabled = await seller.auth.authenticator_enabled()
            if enabled is None:
                Display.info("Roblox did not say whether the account uses an authenticator app. Selling will show it")
            if enabled is not False:
                return
            view = page("Authenticator App is off for this Roblox account", lambda: (
                *AUTHENTICATOR_HELP[:2], *self._describe_code(seller.authenticator)))
            with self.console.screen(view):
                answer = await self.console.choose("Turn it on, then check again", [
                    Option("check", "Check again"), Option("key", "Enter another setup key"), Option("exit", "Exit")])
            if answer == "key":
                await self._set_authenticator("Two-step verification")
            elif answer == "exit":
                self._exit()

    # The first settings

    async def _choose_mode(self):
        with self.console.screen(page(f"Step 3 of {STEPS} · Selling", (
            "AutoSeller can show each item with its prices and wait for you, or sell everything by itself.",))):
            await self.ask_mode()

    async def ask_mode(self):
        answer = await self.console.choose("How should AutoSeller sell?", [
            Option(True, "Ask me about every item", "recommended"),
            Option(False, "Sell everything by itself", "starts as soon as AutoSeller opens"),
        ], keys={"esc": None}, start=not self.seller.saved_settings.auto_sell)
        if answer is not None:
            self.seller.save_settings({("Auto_Sell", "Ask_Before_Sell"): answer})

    async def _choose_undercut(self):
        with self.console.screen(page(f"Step 4 of {STEPS} · Price", (
            "The suggested price is a little below the lowest offer, so that your copy sells first.",))):
            await self.ask_undercut()

    async def ask_undercut(self):
        presets = {"5": ("percent", 5), "10": ("percent", 10), "one": ("robux", 1), "same": ("robux", 0)}
        answer = await self.console.choose("How far below the lowest offer?", [
            Option("5", "5 percent"), Option("10", "10 percent"), Option("one", "1 Robux"),
            Option("same", "The same price"), Option("percent", "Another percentage"),
            Option("robux", "Another number of Robux"),
        ], keys={"esc": None})
        if answer is None:
            return
        kind, amount = presets.get(answer, (answer, None))
        if amount is None:
            amount = await self.console.ask_number("How far below the lowest offer?", NumberField(
                "Percent" if kind == "percent" else "Robux", 5, 0, 99 if kind == "percent" else 999_999_999))
            if amount is None:
                return
        self.seller.save_settings({("Auto_Sell", "Under_Cut", "Type"): kind, ("Auto_Sell", "Under_Cut", "Value"): amount})

    async def _choose_discord(self):
        with self.console.screen(page(f"Step 5 of {STEPS} · Discord", (
            "Your own Discord bot can show the same panel, so that you can sell from your phone.",))):
            if await self.console.choose("Do you want a Discord panel?", [
                Option("no", "No, only the console", "you can add it later"), Option("yes", "Yes, set up a bot"),
            ], keys={"esc": "no"}) == "yes":
                await self.ask_bot()

    async def ask_bot(self):
        """Ask for the Discord bot and its owners, and turn the panel on."""
        problem = ""
        while True:
            with self.console.screen(page("Discord bot", TOKEN_HELP, problem)):
                token = await self.console.ask_text("The token of your Discord bot", TextField(
                    "Token", secret=True, check=lambda text: "" if len(text) > 40 else "paste the token"))
                if token is None:
                    return
                try:
                    with self.console.busy("Checking the token with Discord"):
                        name = await find_bot(token)
                except (aiohttp.ClientError, asyncio.TimeoutError, LookupError) as error:
                    problem = f"Could not reach Discord ({type(error).__name__}). Try again."
                    continue
            if name:
                break
            problem = "Discord rejected this token."
        Display.success(f"Found the Discord bot {name}")
        self.seller.save_settings({("Discord_Bot", "Token"): token, ("Discord_Bot", "Enabled"): True,
                                   ("Discord_Bot", "Prefix"): self.seller.saved_settings.bot_prefix or "!"})
        await self.ask_owners()

    async def ask_owners(self):
        owners = ", ".join(map(str, self.seller.saved_settings.owners_list))
        with self.console.screen(page("Who may use the Discord panel", (
            "Enter Discord user IDs. To copy one, turn on Developer Mode in the Advanced settings of Discord and "
            "right-click the user.", "Leave it empty to let in only the owner of the bot."))):
            text = await self.console.ask_text("Discord user IDs", TextField("IDs", owners, check=check_ids))
        if text is not None:
            self.seller.save_settings({("Discord_Bot", "Owner_IDs"): split_ids(text)})
