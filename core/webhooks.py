"""Messages to Discord webhooks."""
import asyncio

import aiohttp

from core.constants import WEBHOOK_PATTERN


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
