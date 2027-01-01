"""The Roblox cookie: saving a renewed one, and waiting for a new one after it has expired."""
import asyncio

from core.display import Display


class CookieKeeper:
    check_interval = 2

    def __init__(self, seller):
        self.seller = seller
        self.expired = False

    def save(self, old, new):
        try:
            saved = self.seller.config_file.read_cookie() == new or self.seller.config_file.replace_cookie(old, new)
        except OSError as error:
            Display.error(f"There is a new cookie, but config.json could not be updated ({type(error).__name__})")
            return
        if saved:
            Display.success("Saved the new Roblox cookie to config.json")
        else:
            Display.error("The new Roblox cookie is for this run only, because config.json holds a different one")

    def _set_expired(self, expired):
        self.expired = expired
        if self.seller.control_panel and not self.seller.closing:
            # Not awaited: the panel may itself be waiting for the action that needs the cookie.
            self.seller.run_aside(self.seller.control_panel.refresh())

    async def wait_for_new(self, rejected):
        self._set_expired(True)
        try:
            if self.seller.console.live:
                return await self.seller.console.interject(self.seller.setup.ask_new_cookie(rejected))
            Display.error("The Roblox cookie has expired. Paste a new one into Cookie in config.json and save the "
                          "file. AutoSeller will continue by itself")
            return await self.watch_file(rejected)
        finally:
            self._set_expired(False)

    async def watch_file(self, rejected):
        """Return a cookie the user saves in config.json while AutoSeller is running, or None when it closes."""
        while not self.seller.closing:
            cookie = self.seller.config_file.read_cookie()
            if cookie and cookie not in rejected:
                return cookie
            await asyncio.sleep(self.check_interval)
