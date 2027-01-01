import base64
import imaplib
import json
import re
import socketserver
import threading
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.authenticator import Authenticator
from core.clients import AccountError, Auth
from core.mailbox import CodeMailbox, MailboxError, find_code, is_roblox_sender
from core.main_tools import ConfigLoader

# The shared secret from the RFC 6238 test vectors.
SECRET = "GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ"
LISTING_URL = "https://apis.roblox.com/marketplace-sales/v1/item/item-a/instance/a/resale"


def email(text="", html=None, subject="Roblox", sender="Roblox <no-reply@roblox.com>"):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")
    return message


class ImapHandler(socketserver.StreamRequestHandler):
    def handle(self):
        messages = self.server.messages
        self.wfile.write(b"* OK ready\r\n")
        for line in self.rfile:
            tag, command = line.decode().strip().split(" ", 1)
            self.server.commands.append(command)
            status = "OK done"
            if command.startswith("CAPABILITY"):
                self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
            elif command.startswith("LOGIN") and '"app-password"' not in command:
                status = "NO [AUTHENTICATIONFAILED] Invalid credentials"
            elif command.startswith("EXAMINE"):
                self.wfile.write(f"* {len(messages)} EXISTS\r\n"
                                 f"* OK [UIDNEXT {max(messages, default=0) + 1}] Predicted\r\n".encode())
            elif command.startswith("UID SEARCH"):
                first = int(re.search(r"UID (\d+):\*", command)[1])
                # Per RFC 3501, N:* matches the newest message even when it is older than N.
                found = [uid for uid in messages if uid >= first] or [max(messages)] if messages else []
                self.wfile.write(f"* SEARCH {' '.join(map(str, found))}\r\n".encode())
            elif command.startswith("UID FETCH"):
                uid = int(command.split()[2])
                raw = messages[uid].as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                if "HEADER" in command:
                    raw = f"From: {messages[uid]['From']}\r\n\r\n".encode()
                self.wfile.write(f"* 1 FETCH (UID {uid} BODY[] {{{len(raw)}}}\r\n".encode() + raw + b")\r\n")
            self.wfile.write(f"{tag} {status}\r\n".encode())
            if command == "LOGOUT":
                return


class MailServerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), ImapHandler)
        self.server.daemon_threads = True
        self.server.messages = {7: email("111111")}
        self.server.commands = []
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.connect = Mock(side_effect=lambda host, timeout, ssl_context:
                            imaplib.IMAP4("127.0.0.1", self.server.server_address[1], timeout))
        connection = patch("core.mailbox.imaplib.IMAP4_SSL", self.connect)
        connection.start()
        self.addCleanup(connection.stop)
        self.mailbox = CodeMailbox("imap.example.com", "me@example.com", "app-password", timeout=2, interval=0.01)

    def deliver(self, message):
        self.server.messages[max(self.server.messages) + 1] = message


class MailboxTests(MailServerCase):
    async def test_returns_only_a_new_code_from_roblox(self):
        async def send():
            self.deliver(email("222222", sender="Roblox <no-reply@roblox.com.example.net>"))
            self.deliver(email("Your code is 333333"))

        self.assertEqual(await self.mailbox.code_after(send), "333333")
        # The mailbox stays untouched, and other people's mail is never downloaded.
        self.assertTrue(any(command.startswith("EXAMINE") for command in self.server.commands))
        bodies = [command for command in self.server.commands if command.endswith("(BODY.PEEK[])")]
        self.assertEqual(bodies, ["UID FETCH 9 (BODY.PEEK[])"])
        self.assertTrue(self.connect.call_args.kwargs["ssl_context"].check_hostname)

    async def test_resale_alert_is_not_mistaken_for_a_code(self):
        async def send():
            self.deliver(email("Your code is 333333"))
            self.deliver(email("Regional Location: Moscow\n101000\n", subject="Security Alert: Resale Attempt for me"))

        self.assertEqual(await self.mailbox.code_after(send), "333333")

    async def test_old_code_is_not_reused(self):
        self.mailbox.timeout = 0.05
        with self.assertRaisesRegex(MailboxError, "No Roblox code arrived"):
            await self.mailbox.code_after(AsyncMock())

    async def test_rejected_password_does_not_leak(self):
        self.mailbox.password = "secret-value"
        with self.assertRaisesRegex(MailboxError, "app password") as caught:
            await self.mailbox.check()
        self.assertNotIn("secret-value", str(caught.exception))

    def test_gmail_app_password_spaces_are_removed(self):
        self.assertEqual(CodeMailbox("imap.gmail.com", "", "abcd\xa0efgh ijkl").password, "abcdefghijkl")
        self.assertEqual(CodeMailbox("imap.example.com", "", "two words").password, "two words")


class CodeTests(unittest.TestCase):
    def test_finds_code(self):
        styled = "<head><style>p{color:#123123} .a{width:999999px}</style></head><p>Hi user_555555</p><b>654&nbsp;321</b>"
        cases = (
            (email("Hi 2024\n\nYour code is 123456."), "123456"),
            (email("Hello\n  123 456  \nThanks"), "123456"),
            (email("See below", subject="Roblox code: 777888"), "777888"),
            (email("Open https://www.roblox.com/login?ticket=999999\nCode: 123456"), "123456"),
            (email("Call 888-858-2569", html=styled), "654321"),
            (email("No code here, 1234567 or 12345"), None),
        )
        for message, code in cases:
            with self.subTest(code=code, subject=message["Subject"]):
                self.assertEqual(find_code(message), code)

    def test_sender(self):
        for sender, expected in (("Roblox <no-reply@roblox.com>", True), ("a@mail.roblox.com", True),
                                 ("no-reply@notroblox.com", False), ('"no-reply@roblox.com" <a@b.com>', False),
                                 (None, False)):
            self.assertEqual(is_roblox_sender(sender), expected, sender)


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


class ConfirmationTests(MailServerCase):
    async def asyncSetUp(self):
        self.calls = []
        self.challenge_type = "twostepverification"
        self.next_challenge = ""
        self.accept = True
        self.reject_code = False
        with patch("core.clients.ClientSession", return_value=SimpleNamespace(request=self.respond)):
            self.auth = Auth("cookie", self.mailbox)
        self.auth.user_id = 42

    def respond(self, method, url, headers, json=None, **kwargs):
        self.calls.append((method, url.rsplit("/", 1)[-1], headers, json))
        if url == LISTING_URL:
            if "rblx-challenge-id" in headers and self.accept:
                return Response(200)
            return Response(403, {"errors": [{"message": "Challenge is required to authorize the request"}]}, {
                "rblx-challenge-id": "outer", "rblx-challenge-type": self.challenge_type,
                "rblx-challenge-metadata": self.encode({"challengeId": "inner", "actionType": "Generic"}),
            })
        if url.endswith("/users/42/challenges/email/send-code"):
            self.deliver(email("Your code is 123456"))
            return Response(200, {})
        if url.endswith("/users/42/challenges/email/verify"):
            if json["code"] != "123456":
                return Response(400, {"errors": [{"message": "Invalid code"}]})
            return Response(200, {"verificationToken": "token"})
        if url.endswith("/users/42/challenges/authenticator/verify"):
            self.assertRegex(json["code"], r"^\d{6}$")
            if self.reject_code:
                return Response(400, {"errors": [{"message": "Invalid code"}]})
            return Response(200, {"verificationToken": "token"})
        if url == "https://apis.roblox.com/challenge/v1/continue":
            return Response(200, {"challengeId": "outer", "challengeType": self.next_challenge})
        raise AssertionError(url)

    @staticmethod
    def encode(value):
        return base64.b64encode(json.dumps(value).encode()).decode()

    def steps(self):
        return [step for _, step, _, _ in self.calls]

    async def test_listing_is_confirmed_and_retried(self):
        await self.auth.request("PATCH", LISTING_URL, json={"price": 5})
        self.assertEqual(self.steps(), ["resale", "send-code", "verify", "continue", "resale"])
        answer = {"verificationToken": "token", "rememberDevice": False, "challengeId": "inner", "actionType": "Generic"}
        sent = self.calls[3][3]
        self.assertEqual((sent["challengeId"], sent["challengeType"]), ("outer", "twostepverification"))
        self.assertEqual(json.loads(sent["challengeMetadata"]), answer)
        _, _, headers, body = self.calls[-1]
        self.assertEqual(body, {"price": 5})
        self.assertEqual(headers["rblx-challenge-id"], "outer")
        self.assertEqual(json.loads(base64.b64decode(headers["rblx-challenge-metadata"])), answer)

    async def test_authenticator_is_used_instead_of_email(self):
        self.auth.authenticator = Authenticator(SECRET)
        self.auth.authenticator.next_code = AsyncMock(return_value="287082")
        await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale", "verify", "continue", "resale"])
        self.assertEqual(self.calls[1][3], {"challengeId": "inner", "actionType": "Generic", "code": "287082"})
        self.assertFalse(self.server.commands)

    async def test_rejected_authenticator_code_explains_what_to_check(self):
        self.auth.authenticator = Authenticator(SECRET)
        self.reject_code = True
        with self.assertRaisesRegex(AccountError, "setup key.*clock"):
            await self.auth.request("PATCH", LISTING_URL)

    async def test_missing_authenticator_is_explained_without_sending_an_email(self):
        self.challenge_type = "forceauthenticator"
        with self.assertRaisesRegex(AccountError, "Turn on Authenticator App.*Authenticator_2FA"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])

    async def test_repeated_challenge_does_not_loop(self):
        self.accept = False
        with self.assertRaises(AccountError):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps().count("send-code"), 1)

    async def test_captcha_is_left_to_the_user(self):
        self.challenge_type = "captcha"
        with self.assertRaisesRegex(AccountError, "captcha.*Open the item on Roblox"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])

    async def test_further_check_after_the_code_is_left_to_the_user(self):
        self.next_challenge = "captcha"
        with self.assertRaisesRegex(AccountError, "another check"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps().count("resale"), 1)

    async def test_without_mailbox_points_to_the_setting(self):
        self.auth.mailbox = None
        with self.assertRaisesRegex(AccountError, "Email_2FA"):
            await self.auth.request("PATCH", LISTING_URL)
        self.assertEqual(self.steps(), ["resale"])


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
        with patch("core.authenticator.time", side_effect=lambda: clock[0]), \
             patch("core.authenticator.asyncio.sleep", side_effect=advance):
            codes = [await authenticator.next_code() for _ in range(3)]
        self.assertEqual(codes, [authenticator.code_at(step) for step in (101, 102, 103)])

    def test_bad_secret_is_rejected_without_being_shown(self):
        with self.assertRaisesRegex(ValueError, "not a valid setup key") as caught:
            ConfigLoader({"Authenticator_2FA": {"Enabled": True, "Secret": "123456"}})
        self.assertNotIn("123456", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "Set Secret"):
            ConfigLoader({"Authenticator_2FA": {"Enabled": True}})


class ConfigTests(MailServerCase):
    async def test_settings_are_checked_before_start(self):
        settings = {"Enabled": True, "Email": "me@example.com", "App_Password": "wrong", "IMAP_Server": "imap.example.com"}
        with self.assertRaisesRegex(ValueError, "Email_2FA: .*rejected the sign-in"):
            await ConfigLoader({"Email_2FA": settings}).validate_config()
        with patch.dict("os.environ", ROBLOX_EMAIL_PASSWORD="app-password"):
            await ConfigLoader({"Email_2FA": settings}).validate_config()
        with self.assertRaisesRegex(ValueError, "Set Email and App_Password"):
            await ConfigLoader({"Email_2FA": {"Enabled": True}}).validate_config()
        self.assertIsNone(ConfigLoader({}).mailbox)

    def test_ids_accept_text_and_reject_names(self):
        self.assertEqual(ConfigLoader({"Discord_Bot": {"Owner_IDs": ["42"]}}).owners_list, [42])
        with self.assertRaisesRegex(ValueError, "Owner_IDs"):
            ConfigLoader({"Discord_Bot": {"Owner_IDs": ["me"]}})
