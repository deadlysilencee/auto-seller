import asyncio
import imaplib
import re
import ssl
from email import message_from_bytes, policy
from email.utils import parseaddr
from html import unescape
from time import monotonic

# Roblox writes the code either as 123456 or as 123 456.
CODE = r"\d{6}|\d{3}[ \xa0]\d{3}"
CODE_LINE = re.compile(CODE)
CODE_IN_TEXT = re.compile(rf"(?<![\w#-])(?:{CODE})(?![\w-]|[ \xa0]\d)")
HIDDEN_HTML = re.compile(r"<(style|script|head)\b.*?</\1\s*>|<!--.*?-->", re.DOTALL | re.IGNORECASE)


class MailboxError(RuntimeError):
    pass


def is_roblox_sender(header):
    domain = parseaddr(str(header or ""))[1].rpartition("@")[2].casefold()
    return domain == "roblox.com" or domain.endswith(".roblox.com")


def _find_in_text(text):
    text = re.sub(r"https?://\S+", " ", text)
    # A code alone on its line beats digits inside a sentence, such as a username.
    for line in text.splitlines():
        if CODE_LINE.fullmatch(line.strip()):
            return re.sub(r"\D", "", line)
    match = CODE_IN_TEXT.search(text)
    return re.sub(r"\D", "", match.group()) if match else None


def find_code(message):
    subject = str(message["Subject"] or "")
    # Roblox also emails an alert for every resale attempt. Its location details may look like a code.
    if "security alert" in subject.casefold():
        return None
    code = _find_in_text(subject)
    for kind in ("plain", "html"):
        if code:
            break
        body = message.get_body(preferencelist=(kind,))
        if body is None:
            continue
        try:
            text = body.get_content()
        except LookupError:  # Unknown charset
            continue
        if kind == "html":
            text = unescape(re.sub(r"<[^>]+>", "\n", HIDDEN_HTML.sub(" ", text)))
        code = _find_in_text(text)
    return code


class CodeMailbox:
    """Reads Roblox verification codes from the account owner's mailbox over IMAP."""

    def __init__(self, host, address, password, *, timeout=120, interval=3):
        self.host = host
        self.address = address
        # Google shows app passwords in groups separated by (non-breaking) spaces.
        self.password = "".join(password.split()) if host == "imap.gmail.com" else password
        self.timeout = timeout
        self.interval = interval

    def _open(self):
        try:
            # imaplib skips certificate checks unless it gets an explicit context.
            client = imaplib.IMAP4_SSL(self.host, timeout=30, ssl_context=ssl.create_default_context())
        except (OSError, imaplib.IMAP4.error) as error:
            raise MailboxError(f"Could not connect to {self.host} ({type(error).__name__})") from error
        try:
            client.login(self.address, self.password)
            status, _ = client.select("INBOX", readonly=True)
            next_uid = client.response("UIDNEXT")[1][0]
            if status != "OK" or next_uid is None:
                raise MailboxError(f"Could not open the inbox on {self.host}")
            return client, int(next_uid)
        except (OSError, UnicodeError, imaplib.IMAP4.error) as error:
            self._close(client)
            raise MailboxError(f"{self.host} rejected the sign-in. Check the address, the app password "
                               "and that IMAP access is on") from error
        except MailboxError:
            self._close(client)
            raise

    @staticmethod
    def _close(client):
        try:
            client.logout()
        except (OSError, imaplib.IMAP4.error):
            pass

    @staticmethod
    def _fetch(client, uid, part):
        _, data = client.uid("FETCH", str(uid), f"(BODY.PEEK[{part}])")
        raw = next((row[1] for row in data if isinstance(row, tuple)), b"")
        return message_from_bytes(raw, policy=policy.default)

    def _check_new(self, client, next_uid, checked):
        try:
            client.noop()
            _, data = client.uid("SEARCH", None, f"UID {next_uid}:*")
            # "N:*" always includes the newest message, even one older than N.
            uids = {int(uid) for uid in (data[0] or b"").split()} - checked
            for uid in sorted((uid for uid in uids if uid >= next_uid), reverse=True):
                checked.add(uid)
                if is_roblox_sender(self._fetch(client, uid, "HEADER.FIELDS (FROM)")["From"]):
                    code = find_code(self._fetch(client, uid, ""))
                    if code:
                        return code
        except (OSError, imaplib.IMAP4.error) as error:
            raise MailboxError(f"Lost the connection to {self.host} ({type(error).__name__})") from error
        return None

    async def check(self):
        client, _ = await asyncio.to_thread(self._open)
        await asyncio.to_thread(self._close, client)

    async def code_after(self, send):
        """Call send() and return the code from a Roblox email that arrives after it."""
        client, next_uid = await asyncio.to_thread(self._open)
        try:
            await send()
            checked = set()
            deadline = monotonic() + self.timeout
            while True:
                code = await asyncio.to_thread(self._check_new, client, next_uid, checked)
                if code:
                    return code
                if monotonic() >= deadline:
                    raise MailboxError(f"No Roblox code arrived in the inbox within {self.timeout} seconds")
                await asyncio.sleep(self.interval)
        finally:
            await asyncio.to_thread(self._close, client)
