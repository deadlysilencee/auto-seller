"""Keys, the mouse and the abilities of the terminal, on Windows and elsewhere."""
import os
import re
import sys
from collections import deque
from time import monotonic, sleep

from core.console.parts import Mouse
from core.graphics.picture import Graphics

# Ask for the background color, the size of a character cell and the list of features. All terminals answer the last one.
GRAPHICS_QUERY = "\x1b]11;?\x1b\\\x1b[16t\x1b[c"
GRAPHICS_TIMEOUT = 0.5
FEATURES = re.compile(r"\x1b\[\?([\d;]+)c")


def parse_graphics(reply):
    """Read the answer to GRAPHICS_QUERY. Return None if the terminal cannot show Sixel pictures."""
    features = FEATURES.search(reply)
    if not features or "4" not in features[1].split(";")[1:]:
        return None
    size = re.search(r"\x1b\[6;(\d+);(\d+)t", reply)
    height, width = map(int, size.groups()) if size else (20, 10)
    if not (4 <= width <= 50 and 8 <= height <= 100):
        return None
    color = re.search(r"\x1b\]11;rgb:([\da-f]+)/([\da-f]+)/([\da-f]+)", reply, re.IGNORECASE)
    return Graphics(width, height, color and tuple(int(part, 16) * 255 / (16 ** len(part) - 1) for part in color.groups()))


def ask_graphics(read):
    """Ask the terminal about pictures. `read` returns the characters that have arrived."""
    sys.stdout.write(GRAPHICS_QUERY)
    sys.stdout.flush()
    reply, deadline = "", monotonic() + GRAPHICS_TIMEOUT
    while not FEATURES.search(reply) and monotonic() < deadline:
        reply += read()
        sleep(0.002)
    return parse_graphics(reply)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _Key(ctypes.Structure):
        _fields_ = [("down", wintypes.BOOL), ("repeat", wintypes.WORD), ("code", wintypes.WORD),
                    ("scan", wintypes.WORD), ("char", wintypes.WCHAR), ("state", wintypes.DWORD)]

    class _Mouse(ctypes.Structure):
        _fields_ = [("x", wintypes.SHORT), ("y", wintypes.SHORT), ("buttons", wintypes.DWORD),
                    ("state", wintypes.DWORD), ("flags", wintypes.DWORD)]

    class _Event(ctypes.Union):
        _fields_ = [("key", _Key), ("mouse", _Mouse)]

    class _Record(ctypes.Structure):
        _fields_ = [("type", wintypes.WORD), ("event", _Event)]

    class Terminal:
        special = {0x26: "up", 0x28: "down", 0x25: "left", 0x27: "right", 0x21: "pageup", 0x22: "pagedown",
                   0x0D: "enter", 0x1B: "esc", 0x08: "backspace", 0x09: "tab"}

        def __init__(self):
            self._api = ctypes.WinDLL("kernel32", use_last_error=True)
            self._api.GetStdHandle.restype = wintypes.HANDLE
            self._api.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            self._api.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            self._api.GetNumberOfConsoleInputEvents.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            self._api.ReadConsoleInputW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Record), wintypes.DWORD,
                                                    ctypes.POINTER(wintypes.DWORD))
            self._api.GlobalLock.argtypes = self._api.GlobalUnlock.argtypes = (ctypes.c_void_p,)
            self._api.GlobalLock.restype = ctypes.c_void_p
            self._windows = ctypes.WinDLL("user32")
            self._windows.OpenClipboard.argtypes = (wintypes.HWND,)
            self._windows.GetClipboardData.restype = ctypes.c_void_p
            self._input = self._api.GetStdHandle(-10)
            self._output = self._api.GetStdHandle(-11)
            self._modes = None
            self._events = deque()
            self.graphics = None
            # Newer terminals draw block characters themselves and find other symbols in any font.
            self.classic = not any(os.environ.get(name) for name in ("WT_SESSION", "TERM_PROGRAM", "TERMINAL_EMULATOR"))

        def _read_mode(self, handle):
            mode = wintypes.DWORD()
            return mode.value if self._api.GetConsoleMode(handle, ctypes.byref(mode)) else None

        def start(self):
            """Turn on escape sequences and mouse input. Return False when this is not a real console."""
            modes = self._read_mode(self._input), self._read_mode(self._output)
            if None in modes or not self._api.SetConsoleMode(self._output, modes[1] | 0x0004):
                return False
            self._modes = modes
            # Mouse input replaces QuickEdit selection. Ctrl+C keeps arriving as a signal.
            self._api.SetConsoleMode(self._input, modes[0] & ~(0x0002 | 0x0004 | 0x0040 | 0x0200) | 0x0001 | 0x0010 | 0x0080)
            self.graphics = ask_graphics(lambda: "".join(
                record.event.key.char for record in self._records()
                if record.type == 1 and record.event.key.down and record.event.key.char != "\0"))
            if self.graphics:  # A program that opens Windows Terminal as the default one does not set WT_SESSION.
                self.classic = False
            return True

        def stop(self):
            if self._modes:
                self._api.SetConsoleMode(self._input, self._modes[0])
                self._api.SetConsoleMode(self._output, self._modes[1])
                self._modes = None

        def clipboard(self):
            """Return the copied text. The console reads it only when the user asks to paste."""
            if not self._windows.OpenClipboard(None):
                return ""
            try:
                handle = self._windows.GetClipboardData(13)  # CF_UNICODETEXT
                address = handle and self._api.GlobalLock(handle)
                if not address:
                    return ""
                try:
                    return ctypes.wstring_at(address)
                finally:
                    self._api.GlobalUnlock(handle)
            finally:
                self._windows.CloseClipboard()

        def _translate(self, record):
            if record.type == 1:
                key = record.event.key
                if not key.down:
                    # Pasted characters that the current keyboard layout lacks arrive when Alt is released.
                    return [key.char] if key.code == 0x12 and key.char != "\0" else []
                name = self.special.get(key.code) or {"\x03": "interrupt", "\x16": "paste", "\0": ""}.get(key.char, key.char)
                return [name] * max(1, key.repeat) if name else []
            if record.type == 2:
                mouse = record.event.mouse
                # No flags means a button changed. Flag 2 is the second press of a double click.
                if mouse.flags in (0, 2) and mouse.buttons & 1:
                    return [Mouse("click", mouse.x, mouse.y)]
                if mouse.flags == 0 and mouse.buttons & 2:
                    return [Mouse("paste", mouse.x, mouse.y)]
                if mouse.flags == 4:
                    return [Mouse("wheeldown" if mouse.buttons & 0x80000000 else "wheelup", mouse.x, mouse.y)]
                return [Mouse("move", mouse.x, mouse.y)]
            return []

        def _records(self):
            """Return the console input that has arrived."""
            count = wintypes.DWORD()
            if not self._api.GetNumberOfConsoleInputEvents(self._input, ctypes.byref(count)) or not count.value:
                return []
            records = (_Record * min(count.value, 128))()
            self._api.ReadConsoleInputW(self._input, records, len(records), ctypes.byref(count))
            return records[:count.value]

        def read(self):
            """Return the next key name or Mouse event, or None."""
            if not self._events:
                for record in self._records():
                    self._events.extend(self._translate(record))
            return self._events.popleft() if self._events else None
else:
    import select
    import termios
    import tty

    class Terminal:
        def __init__(self):
            self._input = sys.stdin.fileno()
            self._mode = None
            self._events = deque()
            self.graphics, self.classic = None, False

        def start(self):
            """Read keys without waiting for Enter. Return False when this is not a real console."""
            if os.environ.get("TERM", "dumb") == "dumb":
                return False
            self._mode = termios.tcgetattr(self._input)
            tty.setcbreak(self._input)
            self.graphics = ask_graphics(self._characters)
            return True

        def stop(self):
            if self._mode is not None:
                termios.tcsetattr(self._input, termios.TCSADRAIN, self._mode)
                self._mode = None

        def _characters(self):
            if not select.select([self._input], [], [], 0)[0]:
                return ""
            return os.read(self._input, 1024).decode(errors="ignore")

        def read(self):
            """Return the next key name or Mouse event, or None."""
            if not self._events:
                self._events.extend(parse_input(self._characters()))
            return self._events.popleft() if self._events else None


INPUT_PATTERN = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b[\[O]([0-9;?]*[~A-Za-z])|"
                           r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(.)", re.DOTALL)
SEQUENCES = {"A": "up", "B": "down", "D": "left", "C": "right", "5~": "pageup", "6~": "pagedown"}
CHARACTERS = {"\r": "enter", "\n": "enter", "\x1b": "esc", "\x08": "backspace", "\x7f": "backspace", "\t": "tab",
              "\x03": "interrupt"}


def parse_input(data):
    """Translate what a Unix terminal sends into key names and Mouse events."""
    for button, x, y, pressed, sequence, char in INPUT_PATTERN.findall(data):
        if button:
            button = int(button)
            action = {64: "wheelup", 65: "wheeldown"}.get(button, "click" if button == 0 and pressed == "M" else "move")
            yield Mouse(action, int(x) - 1, int(y) - 1)
        elif sequence:
            if sequence in SEQUENCES:
                yield SEQUENCES[sequence]
        elif char:  # An empty one is a late answer to GRAPHICS_QUERY.
            yield CHARACTERS.get(char, char)
