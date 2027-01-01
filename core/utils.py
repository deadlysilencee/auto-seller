import asyncio
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import aiohttp

from .constants import WEBHOOK_PATTERN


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


def define_status(flag):
    return "on" if flag else "off"


def define_sale_price(undercut_amount, undercut_type, limit_price, lowest_price):
    if undercut_type in ("robux", "amount"):
        target = lowest_price - undercut_amount
    else:
        target = round(lowest_price * (100 - undercut_amount) / 100)
        if undercut_amount:  # Rounding must not cancel the undercut on cheap items.
            target = min(target, lowest_price - 1)
    return max(1, limit_price, target)


async def is_webhook_exists(url):
    if not WEBHOOK_PATTERN.fullmatch(url):
        return False
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(url) as response:
                return response.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


async def send_webhook(url, data):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        for attempt in range(2):
            async with session.post(url, json=data) as response:
                if response.status == 429 and attempt == 0:
                    delay = float((await response.json()).get("retry_after", 1))
                    if 0 <= delay <= 60:
                        await asyncio.sleep(delay)
                        continue
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"Discord webhook returned HTTP {response.status}")
                return
