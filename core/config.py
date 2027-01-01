"""The settings in config.json, and the lists of items AutoSeller keeps in files."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from core.roblox.authenticator import Authenticator
from core.webhooks import is_webhook_exists


def load_file(path):
    with open(path, encoding="utf-8-sig") as source:
        return json.load(source)


class FileSync(set):
    def __init__(self, filename):
        self.filename = Path(filename)
        items = load_file(self.filename) if self.filename.exists() else []
        if not isinstance(items, list):
            raise ValueError(f"Expected a list of asset IDs in {filename}")
        super().__init__(int(item) for item in items)

    def _save(self, items):
        self.filename.parent.mkdir(parents=True, exist_ok=True)
        output = NamedTemporaryFile(mode="w", dir=self.filename.parent, delete=False)
        path = Path(output.name)
        try:
            with output:
                json.dump(sorted(items), output)
            os.replace(path, self.filename)
        finally:
            path.unlink(missing_ok=True)

    def add(self, item):
        if item not in self:
            self._save(self | {item})
            super().add(item)

    def discard(self, item):
        if item in self:
            self._save(self - {item})
            super().discard(item)

    def clear(self):
        self._save(set())
        super().clear()


class ConfigFile:
    """Reads config.json and changes single settings in it. Everything else in the file stays."""

    def __init__(self, filename, template=None):
        self.filename = Path(filename)
        self.template = template

    def load(self):
        """Return the settings, or the template before the first start."""
        source = self.filename if self.filename.exists() or not self.template else self.template
        try:
            config = load_file(source)
        except ValueError as error:
            raise ValueError(f"{source.name} has a typo: {error}") from None
        if not isinstance(config, dict):
            raise ValueError(f"{source.name} must start with a brace, like config.example.json")
        return config

    def save(self, changes):
        """Store values such as {("Auto_Sell", "Keep_Copy"): 1} and return all settings."""
        config = self.load()
        for (*groups, name), value in changes.items():
            target = config
            for group in groups:
                target = target.setdefault(group, {})
            target[name] = value
        self._write(f"{json.dumps(config, indent=4, ensure_ascii=False)}\n".encode())
        return config

    def read_cookie(self):
        try:
            return load_file(self.filename).get("Cookie", "").strip()
        except (OSError, ValueError, AttributeError):  # The user may be in the middle of saving the file.
            return ""

    def replace_cookie(self, old, new):
        """Return False if the file holds a different cookie, for example one the user has just pasted."""
        if self.read_cookie() != old:
            return False
        original = self.filename.read_bytes()
        updated = original.replace(old.encode(), json.dumps(new)[1:-1].encode())
        if json.loads(updated.decode("utf-8-sig")) != {**load_file(self.filename), "Cookie": new}:
            return False
        self._write(updated)
        return True

    def _write(self, data):
        output = NamedTemporaryFile(dir=self.filename.parent, delete=False)
        path = Path(output.name)
        try:
            with output:
                output.write(data)
            os.replace(path, self.filename)
        finally:
            path.unlink(missing_ok=True)


def read_ids(name, values):
    try:
        return [int(value) for value in values]
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a list of numeric IDs") from None


class ConfigLoader:
    under_cut_types = ("robux", "percent")
    sort_items_types = ("name", "creator", "price")

    def __init__(self, config: dict):
        self.presence_enabled = config.get("Discord_Rich_Presence", False)

        # A missing or damaged key does not stop the program here, because the console asks for it.
        self.authenticator, self.authenticator_problem = None, ""
        try:
            self.authenticator = Authenticator(os.environ.get("ROBLOX_AUTHENTICATOR_SECRET")
                                               or config.get("Authenticator_2FA", {}).get("Secret", ""))
        except ValueError as error:
            self.authenticator_problem = str(error)

        discord_bot = config.get("Discord_Bot", {})
        self.discord_bot = discord_bot.get("Enabled", False)
        self.bot_token = discord_bot.get("Token", "").strip()
        self.bot_prefix = discord_bot.get("Prefix", "").strip()
        self.owners_list = read_ids("Owner_IDs", discord_bot.get("Owner_IDs", []))

        webhooks = config.get("Webhook", {})
        self.user_to_ping = f"<@{webhooks['User_To_Ping']}>" if webhooks.get("User_To_Ping") else ""

        buy_webhook = webhooks.get("OnBuy", {})
        self.buy_webhook_url = buy_webhook.get("Url", "").strip()
        self.buy_webhook = buy_webhook.get("Enabled", False)

        sale_webhook = webhooks.get("OnSale", {})
        self.sale_webhook_url = sale_webhook.get("Url", "").strip()
        self.sale_webhook = sale_webhook.get("Enabled", False)

        auto_sell = config.get("Auto_Sell", {})
        self.auto_sell = not auto_sell.get("Ask_Before_Sell", True)
        self.save_progress = auto_sell.get("Save_Progress", True)
        self.skip_on_sale = auto_sell.get("Skip_OnSale", auto_sell.get("Hide_OnSale", False))
        self.skip_if_cheapest = auto_sell.get("Skip_If_Cheapest", False)
        self.sort_items_by = auto_sell.get("Sort_Items_By", "name")
        self.keep_serials = auto_sell.get("Keep_Serials", 0)
        self.keep_copy = auto_sell.get("Keep_Copy", 0)
        self.creators_blacklist = read_ids("Creators_Blacklist", auto_sell.get("Creators_Blacklist", []))

        under_cut = auto_sell.get("Under_Cut", {})
        self.under_cut_type = under_cut.get("Type", "percent").strip()
        self.under_cut_amount = under_cut.get("Value", 10)

    async def validate_config(self):
        if not self.authenticator:
            raise ValueError(self.authenticator_problem)
        if self.discord_bot and not (self.bot_token and self.bot_prefix):
            raise ValueError("Set the Discord bot token and command prefix")
        if self.under_cut_type not in self.under_cut_types:
            raise ValueError(f"Under_Cut.Type must be one of {self.under_cut_types}")
        if self.sort_items_by not in self.sort_items_types:
            raise ValueError(f"Sort_Items_By must be one of {self.sort_items_types}")
        if any(type(value) is not int or value < 0 for value in
               (self.keep_serials, self.keep_copy, self.under_cut_amount)):
            raise ValueError("Keep_Serials, Keep_Copy and Under_Cut.Value require non-negative integers")
        if self.under_cut_type == "percent" and self.under_cut_amount > 100:
            raise ValueError("Under_Cut.Value cannot exceed 100 percent")
        for name, enabled, url in (("OnBuy", self.buy_webhook, self.buy_webhook_url),
                                   ("OnSale", self.sale_webhook, self.sale_webhook_url)):
            if enabled and not await is_webhook_exists(url):
                raise ValueError(f"Could not verify the {name} Discord webhook")
