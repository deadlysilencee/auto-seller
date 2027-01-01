import os

from ..authenticator import Authenticator
from ..mailbox import CodeMailbox, MailboxError
from ..utils import is_webhook_exists

__all__ = ("ConfigLoader",)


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

        email_2fa = config.get("Email_2FA", {})
        self.mailbox = None
        if email_2fa.get("Enabled", False):
            self.mailbox = CodeMailbox(
                email_2fa.get("IMAP_Server", "").strip().lower() or "imap.gmail.com",
                email_2fa.get("Email", "").strip(),
                (os.environ.get("ROBLOX_EMAIL_PASSWORD") or email_2fa.get("App_Password", "")).strip(),
            )

        authenticator = config.get("Authenticator_2FA", {})
        self.authenticator = None
        if authenticator.get("Enabled", False):
            self.authenticator = Authenticator(
                os.environ.get("ROBLOX_AUTHENTICATOR_SECRET") or authenticator.get("Secret", ""))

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
        if self.mailbox:
            if not (self.mailbox.address and self.mailbox.password):
                raise ValueError("Set Email and App_Password in Email_2FA")
            try:
                await self.mailbox.check()
            except MailboxError as error:
                raise ValueError(f"Email_2FA: {error}") from error
        for name, enabled, url in (("OnBuy", self.buy_webhook, self.buy_webhook_url),
                                   ("OnSale", self.sale_webhook, self.sale_webhook_url)):
            if enabled and not await is_webhook_exists(url):
                raise ValueError(f"Could not verify the {name} Discord webhook")
