"""Requests to Roblox: the account, quotas, two-step confirmations and renewed cookies."""
import asyncio
import base64
import json
import logging
import re
from math import isfinite
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from core.display import Display

ClientSession = aiohttp.ClientSession
COOKIE_NAME = ".ROBLOSECURITY"
USER_URL = "https://users.roblox.com/v1/users/authenticated"
# Roblox's "Log out of all other sessions". It answers with a new cookie for this session.
RENEW_URL = "https://auth.roblox.com/v1/logoutfromallsessionsandreauthenticate"
# The API describes two-step methods as numbers, and Roblox's own pages use names.
TWO_STEP_METHODS = ("email", "sms", "authenticator", "recoverycode", "securitykey", "crossdevice", "password", "passkey")
# Challenges that only say no. AutoSeller accepts that and does not try to get around it.
REFUSALS = ("denied", "blocksession")
logger = logging.getLogger(__name__)


class RobloxError(RuntimeError):
    pass


class AccountError(RobloxError):
    """The account needs attention, so the next request would fail the same way."""


def read_details(encoded):
    """Decode what Roblox sends about a challenge. ValueError says what is wrong with it."""
    encoded = (encoded or "").strip()
    if not encoded:
        raise ValueError("it has no details")
    try:
        # Accept both alphabets, and base64 without the padding at the end.
        standard = encoded.replace("-", "+").replace("_", "/").rstrip("=")
        return json.loads(encoded if encoded.startswith("{") else
                             base64.b64decode(standard + "=" * (-len(standard) % 4), validate=True))
    except ValueError as error:
        raise ValueError("its details have an unknown format") from error


def read_challenge(encoded):
    """Return what a two-step answer needs from the details. ValueError says what is wrong with them."""
    details = read_details(encoded)
    if not isinstance(details, dict) or not details.get("challengeId"):
        # The names help to find the reason. The values may be secret.
        names = ", ".join(sorted(details)) if isinstance(details, dict) else ""
        raise ValueError(f"it has no challengeId, only {names or 'empty details'}")
    return {"challengeId": details["challengeId"], "actionType": details.get("actionType") or "Generic"}


def describe_refusal(challenge_type, encoded):
    """Explain a refusal. Unlike other challenges, it asks for nothing the user or AutoSeller could confirm."""
    try:
        details = read_details(encoded)
        reason = details.get("bodyTranslationKey") if isinstance(details, dict) else None
    except ValueError:
        reason = None
    # Only a plain name like Denied.Something.Body is shown.
    reason = f", {reason}" if isinstance(reason, str) and re.fullmatch(r"[\w.]{1,80}", reason) else ""
    return (f"Roblox refused the action ({challenge_type}{reason}) and offers no way to confirm it, so AutoSeller stopped. "
            "Check on the Roblox website whether your account can list items, and try again later")


class Auth:
    def __init__(self, cookie: str, authenticator=None):
        self.cookie = cookie
        self.authenticator = authenticator
        # save_cookie(old, new) stores a cookie renewed by Roblox. find_cookie(rejected) waits for a working one
        # after the current cookie has died and returns None to give up.
        self.save_cookie = None
        self.find_cookie = None
        self.user_id = None
        self.user_name = None
        self.csrf_token = None
        self._resume_at = {}
        self._waiting = {}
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

    def quota_wait(self, *methods):
        """Seconds until the last request held back by a Roblox quota goes out, or 0. `methods` such as PATCH limit it."""
        until = (time for (method, *_), time in self._waiting.items() if not methods or method in methods)
        return max(0, max(until, default=0) - monotonic())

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

    async def _confirm(self, challenge_id, challenge, cookie):
        """Pass a two-step challenge with the owner's code and return headers for the retry."""
        verify_url = f"https://twostepverification.roblox.com/v1/users/{self.user_id}/challenges/authenticator/verify"
        async with self._confirm_lock:
            Display.info("Roblox asked for a verification code. Getting it from the authenticator")
            try:
                code = await self.authenticator.next_code()
                verified = await self.request("POST", verify_url, json={**challenge, "code": code},
                                              confirm=False, cookie=cookie)
                answer = json.dumps({"verificationToken": verified["verificationToken"],
                                     "rememberDevice": False, **challenge})
                following = await self.request("POST", "https://apis.roblox.com/challenge/v1/continue", json={
                    "challengeId": challenge_id, "challengeType": "twostepverification",
                    "challengeMetadata": answer,
                }, confirm=False, cookie=cookie)
            except (RobloxError, KeyError, TypeError) as error:
                raise AccountError(f"Could not confirm the action with the authenticator code: {error}. Check the "
                                   "setup key and that this computer's clock is correct.") from error
        if following and following.get("challengeType") in REFUSALS:
            raise AccountError(describe_refusal(following["challengeType"], following.get("challengeMetadata")))
        if following and following.get("challengeType"):
            raise AccountError(f"Roblox asked for another check ({following['challengeType']}) after the "
                               "authenticator code. Complete it on Roblox.")
        Display.success("Confirmed the action with the authenticator code")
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

    async def cookie_owner(self, cookie):
        """Return the account the cookie belongs to, or None when Roblox rejects it."""
        try:
            return await self.request("GET", USER_URL, cookie=cookie)
        except AccountError:
            return None

    async def renew_cookie(self):
        """Sign out every other session of the account and switch to the new cookie Roblox sends."""
        # Requests the old cookie fails for meanwhile wait for this lock, and then repeat with the new one.
        async with self._cookie_lock:
            used = self.cookie
            await self.request("POST", RENEW_URL, json={}, cookie=used)
            if self.cookie == used:
                raise RobloxError("Roblox sent no new cookie. The current one stays in use")
            self.csrf_token = None

    async def authenticator_enabled(self):
        """Return whether the account uses an authenticator app, or None when that is unknown."""
        try:
            settings = await self.request(
                "GET", f"https://twostepverification.roblox.com/v1/users/{self.user_id}/configuration")
            methods = {}
            for method in settings["methods"]:
                kind = method["mediaType"]
                methods[TWO_STEP_METHODS[kind] if type(kind) is int else kind.casefold()] = method["enabled"]
        except (RobloxError, LookupError, TypeError, AttributeError):
            return None
        return bool(methods.get("authenticator")) if methods.keys() <= set(TWO_STEP_METHODS) else None

    async def _replace_cookie(self, expired):
        """Return True after switching cookies, or False when Roblox still accepts the current one."""
        async with self._cookie_lock:
            if self.cookie != expired:
                return True
            if await self.cookie_owner(expired) is not None:
                return self.cookie != expired
            rejected = {expired}
            while self.find_cookie and (cookie := await self.find_cookie(rejected)):
                try:
                    owner = await self.cookie_owner(cookie)
                except RobloxError as error:
                    Display.error(f"Could not check the new cookie: {error}")
                    await asyncio.sleep(5)
                    continue
                if owner is not None and self.user_id in (None, owner["id"]):
                    self.use_cookie(cookie)
                    Display.success("The new Roblox cookie works. Continuing")
                    return True
                rejected.add(cookie)
                Display.error("Roblox rejected the new cookie" if owner is None
                              else "The new cookie belongs to another Roblox account")
        raise AccountError("The Roblox cookie is invalid or expired. Start AutoSeller again to enter a new one.")

    def use_cookie(self, cookie):
        """Switch to a cookie that has been checked, and save it."""
        previous, self.cookie, self.csrf_token = self.cookie, cookie, None
        if self.save_cookie and cookie != previous:
            self.save_cookie(previous, cookie)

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
        unreadable = False
        while True:
            while (wait := self._resume_at.get(bucket, 0) - monotonic()) > 0:
                self._waiting[bucket] = monotonic() + wait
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
                                   "then enter its setup key in the AutoSeller settings.")
            if challenge_type in REFUSALS:
                raise AccountError(describe_refusal(challenge_type, metadata))
            # Only the owner's own codes are automated. Every other check stays with the account owner.
            by_code = challenge_id and challenge_type == "twostepverification"
            if not by_code or not self.authenticator or not confirm or confirmation or method == "GET":
                hint = " To confirm by itself, AutoSeller needs the setup key of your authenticator app." \
                    if by_code and not self.authenticator else ""
                raise AccountError("Roblox requires verification for this action (HTTP 403"
                                   f"{', ' + challenge_type if challenge_type else ''}). "
                                   f"Open the item on Roblox and follow the confirmation prompts there.{hint}")
            try:
                challenge = read_challenge(metadata)
            except ValueError as error:
                if not unreadable:  # Roblox did nothing yet, so ask once more. It sends a new challenge then.
                    unreadable = True
                    continue
                raise AccountError(f"Roblox asked for a verification code, but AutoSeller cannot read the request: "
                                   f"{error}. Confirm the action on Roblox, then try again.") from error
            confirmation = await self._confirm(challenge_id, challenge, cookie)

    async def fetch_user_info(self):
        user = await self.request("GET", USER_URL)
        self.user_id, self.user_name = user["id"], user.get("name")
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
