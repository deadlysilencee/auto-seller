import asyncio
import base64
import json
import logging
from math import isfinite
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from .mailbox import MailboxError
from .visuals import Display

ClientSession = aiohttp.ClientSession
COOKIE_NAME = ".ROBLOSECURITY"
USER_URL = "https://users.roblox.com/v1/users/authenticated"
logger = logging.getLogger(__name__)


class RobloxError(RuntimeError):
    pass


class AccountError(RobloxError):
    """The account needs attention, so the next request would fail the same way."""


class Auth:
    def __init__(self, cookie: str, mailbox=None, authenticator=None):
        self.cookie = cookie
        self.mailbox = mailbox
        self.authenticator = authenticator
        # save_cookie(old, new) stores a cookie renewed by Roblox. find_cookie(rejected) waits for a working one
        # after the current cookie has died and returns None to give up.
        self.save_cookie = None
        self.find_cookie = None
        self.user_id = None
        self.csrf_token = None
        self._resume_at = {}
        self._confirm_lock = asyncio.Lock()
        self._cookie_lock = asyncio.Lock()
        self.session = ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            trust_env=True,
            # Send cookie values exactly as Roblox issued them.
            cookie_jar=aiohttp.CookieJar(quote_cookie=False),
        )

    async def close_session(self):
        await self.session.close()

    @staticmethod
    def _reset_delay(headers):
        delays = []
        for name in ("Retry-After", "x-ratelimit-reset"):
            try:
                delay = float(headers[name])
            except (KeyError, TypeError, ValueError):
                continue
            if isfinite(delay) and delay >= 0:
                delays.append(delay)
        return max(delays, default=None)

    @staticmethod
    async def _error_reason(response):
        try:
            body = await response.json()
        except (ValueError, aiohttp.ContentTypeError):
            return response.reason
        if isinstance(body, dict):
            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                body = errors[0]
            if isinstance(body, dict):
                body = body.get("message") or body.get("errorMessage") or body.get("title")
        return body.strip() if isinstance(body, str) and body.strip() else response.reason

    async def _confirm(self, challenge_id, encoded_metadata):
        """Pass a two-step challenge with the owner's code and return headers for the retry."""
        try:
            metadata = json.loads(base64.b64decode(encoded_metadata))
            challenge = {"challengeId": metadata["challengeId"],
                         "actionType": metadata.get("actionType") or "Generic"}
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise AccountError("Roblox sent a verification request AutoSeller cannot read. "
                               "Confirm the action on Roblox.") from error

        source = "authenticator" if self.authenticator else "email"
        code_url = f"https://twostepverification.roblox.com/v1/users/{self.user_id}/challenges/{source}"

        async def send_code():
            await self.request("POST", f"{code_url}/send-code", json=challenge, confirm=False)

        async with self._confirm_lock:
            Display.info(f"Roblox asked for a verification code. Getting it from the {source}")
            try:
                code = await (self.authenticator.next_code() if self.authenticator
                              else self.mailbox.code_after(send_code))
                verified = await self.request("POST", f"{code_url}/verify", json={**challenge, "code": code},
                                              confirm=False)
                answer = json.dumps({"verificationToken": verified["verificationToken"],
                                     "rememberDevice": False, **challenge})
                following = await self.request("POST", "https://apis.roblox.com/challenge/v1/continue", json={
                    "challengeId": challenge_id, "challengeType": "twostepverification",
                    "challengeMetadata": answer,
                }, confirm=False)
            except (RobloxError, MailboxError, KeyError, TypeError) as error:
                advice = " Check the setup key and that this computer's clock is correct." if self.authenticator else ""
                raise AccountError(f"Could not confirm the action with the {source} code: {error}.{advice}") from error
        if following and following.get("challengeType"):
            raise AccountError(f"Roblox asked for another check ({following['challengeType']}) after the {source} code. "
                               "Complete it on Roblox.")
        Display.success(f"Confirmed the action with the {source} code")
        return {"rblx-challenge-id": challenge_id, "rblx-challenge-type": "twostepverification",
                "rblx-challenge-metadata": base64.b64encode(answer.encode()).decode()}

    def _accept_cookie(self, response, used):
        """Switch to the cookie Roblox sends when it renews the session. Old cookies stop working in time."""
        renewed = response.cookies.get(COOKIE_NAME)
        # An empty value means Roblox signed the session out.
        if response.status == 401 or not renewed or not renewed.value or renewed.value == used:
            return
        if used != self.cookie:  # A late reply to a cookie that was already replaced
            return
        self.cookie = renewed.value
        if self.save_cookie:
            self.save_cookie(used, renewed.value)

    async def _cookie_owner(self, cookie):
        try:
            return (await self.request("GET", USER_URL, cookie=cookie))["id"]
        except AccountError:
            return None

    async def _replace_cookie(self, expired):
        """Return True after switching cookies, or False when Roblox still accepts the current one."""
        async with self._cookie_lock:
            if self.cookie != expired:
                return True
            if await self._cookie_owner(expired) is not None:
                return self.cookie != expired
            rejected = {expired}
            while self.find_cookie and (cookie := await self.find_cookie(rejected)):
                try:
                    owner = await self._cookie_owner(cookie)
                except RobloxError as error:
                    Display.error(f"Could not check the new cookie: {error}")
                    await asyncio.sleep(5)
                    continue
                if owner is not None and self.user_id in (None, owner):
                    self.cookie, self.csrf_token = cookie, None
                    Display.success("The new Roblox cookie works. Continuing")
                    return True
                rejected.add(cookie)
                Display.error("Roblox rejected the new cookie" if owner is None
                              else "The new cookie belongs to another Roblox account")
        raise AccountError("The Roblox cookie is invalid or expired. Update ROBLOX_COOKIE or Cookie in config.json.")

    async def request(self, method, url, *, confirm=True, cookie=None, **kwargs):
        target = urlsplit(url)
        if target.scheme != "https" or not (target.hostname or "").endswith(".roblox.com"):
            raise ValueError("Expected an HTTPS Roblox API URL")

        label = f"{method} {target.hostname}{target.path}"
        # Roblox shares an endpoint's quota across item IDs.
        bucket = (method, target.hostname, target.path.rsplit("/", 1)[-1])
        refreshed = False
        rate_retries = 0
        read_retries = 0
        confirmation = {}
        while True:
            while (wait := self._resume_at.get(bucket, 0) - monotonic()) > 0:
                if wait >= 2:
                    logger.warning("Waiting %.1f seconds for the Roblox %s quota", wait, bucket[-1])
                await asyncio.sleep(wait)
            used_cookie = cookie or self.cookie
            headers = dict(confirmation)
            if method != "GET" and self.csrf_token:
                headers["x-csrf-token"] = self.csrf_token
            try:
                async with self.session.request(
                    method, url, headers=headers, allow_redirects=False,
                    cookies={COOKIE_NAME: used_cookie} if used_cookie else {},
                    **kwargs,
                ) as response:
                    self._accept_cookie(response, used_cookie)
                    exhausted = response.headers.get("x-ratelimit-remaining") == "0"
                    if response.status == 429 or exhausted:
                        delay = self._reset_delay(response.headers)
                        if delay is None and response.status == 429:
                            delay = min(60, 5 * 2 ** rate_retries)
                        if delay is not None:
                            self._resume_at[bucket] = max(self._resume_at.get(bucket, 0),
                                                          monotonic() + delay + 0.25)
                    token = response.headers.get("x-csrf-token")
                    if method != "GET" and response.status == 403 and token and not refreshed:
                        self.csrf_token = token
                        refreshed = True
                        continue
                    if response.status == 429 and rate_retries < 5:
                        rate_retries += 1
                        continue
                    if 200 <= response.status < 300:
                        if not await response.read():
                            return None
                        return await response.json()
                    if response.status >= 500 and method == "GET" and read_retries < 2:
                        read_retries += 1
                        retry_delay = 2 ** read_retries
                    else:
                        retry_delay = None
                        reason = await self._error_reason(response)
                        status = response.status
                        challenge_id = response.headers.get("rblx-challenge-id")
                        challenge_type = (response.headers.get("rblx-challenge-type") or "").casefold()
                        metadata = response.headers.get("rblx-challenge-metadata")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                if method != "GET" or read_retries >= 2:
                    raise RobloxError(f"{label} failed ({type(error).__name__})") from error
                read_retries += 1
                retry_delay = 2 ** read_retries
            if retry_delay is not None:
                await asyncio.sleep(retry_delay)
                continue

            if status == 401:
                if cookie:
                    raise AccountError("Roblox rejected the cookie")
                if await self._replace_cookie(used_cookie):
                    continue
            if status != 403 or not (challenge_id or "challenge is required" in (reason or "").casefold()):
                raise RobloxError(f"{label} returned HTTP {status} ({reason})")
            if challenge_type == "forceauthenticator":
                raise AccountError("Roblox allows this action only on accounts with an authenticator app. It is not "
                                   "asking for a code yet. Turn on Authenticator App in the Roblox security settings, "
                                   "then put its setup key into Authenticator_2FA in config.json.")
            # Only the owner's own codes are automated. Every other check stays with the account owner.
            by_code = challenge_id and challenge_type == "twostepverification"
            configured = self.authenticator or self.mailbox
            if not by_code or not configured or not confirm or confirmation or method == "GET":
                hint = " To confirm with codes automatically, set up Authenticator_2FA or Email_2FA in config.json." \
                    if by_code and not configured else ""
                raise AccountError("Roblox requires verification for this action (HTTP 403"
                                   f"{', ' + challenge_type if challenge_type else ''}). "
                                   f"Open the item on Roblox and follow the confirmation prompts there.{hint}")
            confirmation = await self._confirm(challenge_id, metadata)

    async def fetch_user_info(self):
        user = await self.request("GET", USER_URL)
        self.user_id = user["id"]
        return self.user_id

    async def pages(self, url, field, **params):
        seen_cursors = set()
        while True:
            page = await self.request("GET", url, params=dict(params))
            if not isinstance(page, dict) or not isinstance(page.get(field), list):
                raise RobloxError(f"Missing {field} in the response from {url}")
            yield page[field]
            cursor = page.get("nextPageCursor")
            if not cursor:
                return
            if cursor in seen_cursors:
                raise RobloxError(f"Repeated pagination cursor from {url}")
            seen_cursors.add(cursor)
            params["cursor"] = cursor
