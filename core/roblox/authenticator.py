"""Codes of the authenticator app."""
import asyncio
import base64
import hashlib
import hmac
from time import time

PERIOD = 30


class Authenticator:
    """Generates the same six-digit codes as an authenticator app (RFC 6238)."""

    def __init__(self, secret):
        key = "".join(secret.split()).replace("-", "").upper()
        if not key:
            raise ValueError("Enter the setup key of your authenticator app")
        try:
            self.key = base64.b32decode(key + "=" * (-len(key) % 8))
        except ValueError:
            self.key = b""
        if len(self.key) < 10:
            raise ValueError("This is not a whole setup key. Copy the key Roblox shows when you turn on "
                             "Authenticator App, not a six-digit code")
        self._used_step = 0

    @property
    def current(self):
        """The code an authenticator app shows right now, and the seconds until it changes."""
        now = time()
        return self.code_at(int(now // PERIOD)), int(PERIOD - now % PERIOD)

    def code_at(self, step):
        digest = hmac.new(self.key, step.to_bytes(8, "big"), hashlib.sha1).digest()
        offset = digest[-1] & 15
        number = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
        return f"{number % 1_000_000:06}"

    async def next_code(self):
        """Return a code that was not used before. Roblox accepts each code only once."""
        while True:
            now = time()
            step, left = int(now // PERIOD), PERIOD - now % PERIOD
            # A code about to expire could be rejected by the time it arrives.
            if step > self._used_step and left > 2:
                self._used_step = step
                return self.code_at(step)
            await asyncio.sleep(left)
