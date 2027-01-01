import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.config import ConfigLoader
from core.roblox.authenticator import Authenticator
from core.roblox.client import AccountError, Auth, read_challenge
from tests.test_marketplace import SECRET

LISTING_URL = "https://apis.roblox.com/marketplace-sales/v1/item/item-a/instance/a/resale"


class Response:
    reason = "Forbidden"

    def __init__(self, status, body=None, headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.cookies = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self):
        return b"" if self.body is None else b"x"

    async def json(self):
        return self.body


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.challenge_type = "twostepverification"
        self.next_challenge, self.next_details = "", ""
        self.accept = True
        self.reject_code = False
        self.details = [{"challengeId": "inner", "actionType": "Generic"}]  # The last one repeats.
        with patch("core.roblox.client.ClientSession", return_value=SimpleNamespace(request=self.respond)):
            self.auth = Auth("cookie", Authenticator(SECRET))
        self.auth.authenticator.next_code = AsyncMock(return_value="287082")
        self.auth.user_id = 42
        self.configuration = {}

    def respond(self, method, url, headers, json=None, **kwargs):
        self.calls.append((method, url.rsplit("/", 1)[-1], headers, json))
        if url == LISTING_URL:
            if "rblx-challenge-id" in headers and self.accept:
                return Response(200)
            return Response(403, {"errors": [{"message": "Challenge is required to authorize the request"}]}, {
                "rblx-challenge-id": "outer", "rblx-challenge-type": self.challenge_type,
                "rblx-challenge-metadata": self.encode(self.details.pop(0) if len(self.details) > 1 else self.details[0]),
            })
        if url.endswith("/users/42/configuration"):
            return Response(200, self.configuration)
        if url.endswith("/users/42/challenges/authenticator/verify"):
            self.assertRegex(json["code"], r"^\d{6}$")
            if self.reject_code:
                return Response(400, {"errors": [{"message": "Invalid code"}]})
            return Response(200, {"verificationToken": "token"})
        if url == "https://apis.roblox.com/challenge/v1/continue":
            return Response(200, {"challengeId": "outer", "challengeType": self.next_challenge, "challengeMetadata": self.next_details})
        raise AssertionError(url)

    @staticmethod
    def encode(value):
        return base64.b64encode(json.dumps(value).encode()).decode()

    def steps(self):
        return [step for _, step, _, _ in self.calls]

    async def test_listing_is_confirmed_and_retried(self):
        await self.auth.request("PATCH", LISTING_URL, json={"price": 5})
        self.assertEqual(self.steps(), ["resale", "verify", "continue", "resale"])
        self.assertEqual(self.calls[1][3], {"challengeId": "inner", "actionType": "Generic", "code": "287082"})
        answer = {"verificationToken": "token", "rememberDevice": False, "challengeId": "inner", "actionType": "Generic"}
        sent = self.calls[2][3]
        self.assertEqual((sent["challengeId"], sent["challengeType"]), ("outer", "twostepverification"))
        self.assertEqual(json.loads(sent["challengeMetadata"]), answer)
        _, _, headers, body = self.calls[-1]
        self.assertEqual(body, {"price": 5})
        self.assertEqual(headers["rblx-challenge-id"], "outer")
        self.assertEqual(json.loads(base64.b64decode(headers["rblx-challenge-metadata"])), answer)

    async def test_unreadable_request_is_asked_for_again_once(self):
        self.details = [{"userId": "42"}, {"challengeId": "inner"}]
        await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale", "resale", "verify", "continue", "resale"])
        self.calls.clear()
        self.details = [{"userId": "42-secret", "shouldShowRememberDeviceCheckbox": True}]
        with self.assertRaisesRegex(AccountError, "no challengeId, only shouldShow.*, userId") as caught:
            await self.auth.request("PATCH", LISTING_URL)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.steps(), ["resale", "resale"])

    def test_request_is_read_in_every_usual_notation(self):
        details = {"challengeId": "a?>~~", "actionType": None, "note": "\u00ff\u00fe?>"}
        plain = json.dumps(details, ensure_ascii=False)
        standard, safe = (encode(plain.encode()).decode() for encode in (base64.b64encode, base64.urlsafe_b64encode))
        self.assertNotEqual(standard, safe)
        for encoded in (standard, safe, standard.rstrip("="), safe.rstrip("=") + "\n", plain):
            with self.subTest(encoded):
                self.assertEqual(read_challenge(encoded), {"challengeId": "a?>~~", "actionType": "Generic"})
        for encoded, reason in ((None, "no details"), ("", "no details"), ("%%%", "unknown format"),
                                (self.encode([1]), "empty details"), (self.encode({}), "empty details")):
            with self.subTest(encoded), self.assertRaisesRegex(ValueError, reason):
                read_challenge(encoded)

    async def test_rejected_authenticator_code_explains_what_to_check(self):
        self.reject_code = True
        with self.assertRaisesRegex(AccountError, "setup key.*clock"):
            await self.auth.request("PATCH", LISTING_URL)

    async def test_account_without_an_authenticator_app_is_explained(self):
        self.challenge_type = "forceauthenticator"
        with self.assertRaisesRegex(AccountError, "Turn on Authenticator App.*settings"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])

    async def test_repeated_challenge_does_not_loop(self):
        self.accept = False
        with self.assertRaises(AccountError):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps().count("verify"), 1)

    async def test_captcha_is_left_to_the_user(self):
        self.challenge_type = "captcha"
        with self.assertRaisesRegex(AccountError, "captcha.*Open the item on Roblox"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])

    async def test_refusal_is_accepted_and_explained(self):
        self.challenge_type = "denied"
        for details, shown in (({"bodyTranslationKey": "Denied.AutomatedTampering.Body"}, r"\(denied, Denied\.AutomatedTampering\.Body\)"),
                               ({"bodyTranslationKey": "<b>some text"}, r"\(denied\)"), ({"challengeId": "secret"}, r"\(denied\)"),
                               (["secret"], r"\(denied\)")):
            with self.subTest(details):
                self.calls.clear()
                self.details = [details]
                with self.assertRaisesRegex(AccountError, f"refused the action {shown}.*no way to confirm") as caught:
                    await self.auth.request("PATCH", LISTING_URL)
                self.assertNotRegex(str(caught.exception), "secret|prompts")
                self.assertEqual(self.steps(), ["resale"])  # It is not tried again.

    async def test_refusal_after_the_code_is_explained(self):
        self.next_challenge = "blocksession"
        self.next_details = json.dumps({"bodyTranslationKey": "Denied.AutomatedTampering.Body"})
        with self.assertRaisesRegex(AccountError, r"refused the action \(blocksession, Denied\.AutomatedTampering\.Body\)"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale", "verify", "continue"])

    async def test_further_check_after_the_code_is_left_to_the_user(self):
        self.next_challenge = "captcha"
        with self.assertRaisesRegex(AccountError, "another check"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps().count("resale"), 1)

    async def test_without_a_key_the_confirmation_is_left_to_the_user(self):
        self.auth.authenticator = None
        with self.assertRaisesRegex(AccountError, "setup key"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])

    async def test_roblox_says_whether_the_account_uses_an_authenticator(self):
        def methods(*pairs):
            return {"methods": [{"mediaType": kind, "enabled": enabled} for kind, enabled in pairs]}
        for configuration, expected in (
            (methods(("Email", True), ("Authenticator", True)), True), (methods((0, False), (2, True)), True),
            (methods(("Email", True), ("Authenticator", False)), False), (methods((0, True)), False),
            (methods(("Email", True)), False), (methods(("Something new", True)), None), (methods((99, True)), None),
            ({"methods": None}, None), ({}, None),
        ):
            with self.subTest(configuration=configuration):
                self.configuration = configuration
                self.assertIs(await self.auth.authenticator_enabled(), expected)


class AuthenticatorTests(unittest.IsolatedAsyncioTestCase):
    def test_rfc_6238_codes(self):
        authenticator = Authenticator(SECRET.lower())
        for moment, code in ((59, "287082"), (1111111109, "081804"), (20000000000, "353130")):
            self.assertEqual(authenticator.code_at(moment // 30), code)

    async def test_codes_are_never_reused_or_about_to_expire(self):
        clock = [30.0 * 100 + 29]

        async def advance(seconds):
            clock[0] += seconds

        authenticator = Authenticator(SECRET)
        with patch("core.roblox.authenticator.time", side_effect=lambda: clock[0]), \
             patch("core.roblox.authenticator.asyncio.sleep", side_effect=advance):
            codes = [await authenticator.next_code() for _ in range(3)]
        self.assertEqual(codes, [authenticator.code_at(step) for step in (101, 102, 103)])


class ConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticator_is_required(self):
        for settings, problem in (({}, "Enter the setup key"), ({"Secret": "123456"}, "not a whole setup key"),
                                  ({"Enabled": False, "Secret": ""}, "Enter the setup key")):
            with self.assertRaisesRegex(ValueError, problem) as caught:
                await ConfigLoader({"Authenticator_2FA": settings}).validate_config()
            self.assertNotIn("123456", str(caught.exception))
        await ConfigLoader({"Authenticator_2FA": {"Secret": SECRET}}).validate_config()
        with patch.dict("os.environ", ROBLOX_AUTHENTICATOR_SECRET=SECRET):
            await ConfigLoader({}).validate_config()

    async def test_old_email_settings_are_ignored(self):
        await ConfigLoader({"Email_2FA": {"Enabled": True, "App_Password": "x"},
                            "Authenticator_2FA": {"Secret": SECRET}}).validate_config()

    def test_ids_accept_text_and_reject_names(self):
        self.assertEqual(ConfigLoader({"Discord_Bot": {"Owner_IDs": ["42"]}}).owners_list, [42])
        with self.assertRaisesRegex(ValueError, "Owner_IDs"):
            ConfigLoader({"Discord_Bot": {"Owner_IDs": ["me"]}})
