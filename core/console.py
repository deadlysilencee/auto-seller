"""Interactive console: a live screen with buttons, and a typed fallback for plain consoles."""
import asyncio
import logging
import os
import re
import signal
import sys
import textwrap
import unicodedata
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from time import monotonic
from typing import NamedTuple

import aioconsole

from .visuals import BaseColors, Display

BOLD = "\x1b[1m"
RESET = "\x1b[0m"
ACCENT = str(BaseColors.main)
DIM = str(BaseColors.info)
GREEN = str(BaseColors.success)
RED = str(BaseColors.error)
YELLOW = "\x1b[38;2;255;190;0m"
BUTTON = "\x1b[48;2;50;50;50m"
HOVER = "\x1b[1;38;2;255;255;255;48;2;125;0;145m"

# Report every mouse movement, with coordinates in the SGR format.
MOUSE_ON, MOUSE_OFF = "\x1b[?1003h\x1b[?1006h", "\x1b[?1006l\x1b[?1003l"
EVENT_MARKS = {"SUCCESS": ("✓", GREEN), "ERROR": ("✗", RED), "WARNING": ("!", YELLOW),
               "SKIPPING": ("–", DIM), "INFO": ("•", DIM)}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# A held key or a double click on one item must not act on the next one.
SETTLE_SECONDS = 0.3


class ConsoleExit(Exception):
    """The user confirmed leaving the program with Ctrl+C."""


class Option(NamedTuple):
    value: str
    label: str
    hint: str = ""
    enabled: bool = True


class Mouse(NamedTuple):
    action: str  # move, click, wheelup or wheeldown
    x: int
    y: int


class Click(NamedTuple):
    """A click on a button: ("option", position), ("number", value) or ("key", name)."""
    kind: str
    value: object


def _cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def cells(text):
    """Return how many terminal cells the text takes."""
    return sum(map(_cell_width, clean(text)))


def pad(line, width):
    """Cut or extend a line of (text, style) parts to exactly `width` cells."""
    padded = []
    for text, *rest in line:
        kept = ""
        for char in clean(text):
            if _cell_width(char) > width:
                width = 0
                break
            width -= _cell_width(char)
            kept += char
        padded.append((kept, *rest))
    return [*padded, (" " * width, "")]


def clean(text):
    # Item names come from Roblox users, so drop control characters before they reach the terminal.
    return "".join(char for char in str(text) if char.isprintable())


def fit(line, width):
    """Render (text, style) parts into one terminal line of at most `width` cells."""
    output = []
    for text, style, *_ in line:
        kept = ""
        for char in clean(text):
            width -= _cell_width(char)
            if width < 0:
                break
            kept += char
        output.append(f"{style}{kept}{RESET}" if style and kept else kept)
        if width < 0:
            break
    return "".join(output)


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
            self._input = self._api.GetStdHandle(-10)
            self._output = self._api.GetStdHandle(-11)
            self._modes = None
            self._events = deque()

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
            return True

        def stop(self):
            if self._modes:
                self._api.SetConsoleMode(self._input, self._modes[0])
                self._api.SetConsoleMode(self._output, self._modes[1])
                self._modes = None

        def _translate(self, record):
            if record.type == 1 and record.event.key.down:
                key = record.event.key
                name = self.special.get(key.code) or {"\x03": "interrupt", "\0": ""}.get(key.char, key.char)
                return [name] * max(1, key.repeat) if name else []
            if record.type == 2:
                mouse = record.event.mouse
                # No flags means a button changed. Flag 2 is the second press of a double click.
                if mouse.flags in (0, 2) and mouse.buttons & 1:
                    return [Mouse("click", mouse.x, mouse.y)]
                if mouse.flags == 4:
                    return [Mouse("wheeldown" if mouse.buttons & 0x80000000 else "wheelup", mouse.x, mouse.y)]
                return [Mouse("move", mouse.x, mouse.y)]
            return []

        def read(self):
            """Return the next key name or Mouse event, or None."""
            count = wintypes.DWORD()
            if not self._events and self._api.GetNumberOfConsoleInputEvents(self._input, ctypes.byref(count)) \
                    and count.value:
                records = (_Record * min(count.value, 128))()
                self._api.ReadConsoleInputW(self._input, records, len(records), ctypes.byref(count))
                for record in records[:count.value]:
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

        def start(self):
            """Read keys without waiting for Enter. Return False when this is not a real console."""
            if os.environ.get("TERM", "dumb") == "dumb":
                return False
            self._mode = termios.tcgetattr(self._input)
            tty.setcbreak(self._input)
            return True

        def stop(self):
            if self._mode is not None:
                termios.tcsetattr(self._input, termios.TCSADRAIN, self._mode)
                self._mode = None

        def read(self):
            """Return the next key name or Mouse event, or None."""
            if not self._events and select.select([self._input], [], [], 0)[0]:
                self._events.extend(parse_input(os.read(self._input, 1024).decode(errors="ignore")))
            return self._events.popleft() if self._events else None


INPUT_PATTERN = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b[\[O]([0-9;]*[~A-Za-z])|(.)", re.DOTALL)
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
        else:
            yield CHARACTERS.get(char, char)


class NumberField:
    """An input line for a whole number. Until the user edits it, it follows `source`."""

    def __init__(self, label, source, minimum, maximum=999_999_999, presets=(), describe=None):
        self.label = label
        self.source = source if callable(source) else lambda: source
        self.minimum = minimum
        self.maximum = maximum
        self._presets = presets if callable(presets) else lambda: presets
        self.describe = describe
        self._text = None  # None until the user edits the number
        self._replace = True  # The next digit starts a new number, like typing over selected text.

    @property
    def edited(self):
        return self._text is not None

    @property
    def text(self):
        if self.edited:
            return self._text
        value = self.source()
        return "" if value is None else str(value)

    @property
    def number(self):
        return int(self.text) if self.text else None

    @property
    def problem(self):
        if self.number is None:
            return "type a number"
        if self.number < self.minimum:
            return f"minimum is {self.minimum:,}"
        return f"maximum is {self.maximum:,}" if self.number > self.maximum else ""

    def select(self):
        """Make the next digit start a new number."""
        self._replace = True

    def set(self, number):
        self._text, self._replace = str(min(self.maximum, max(self.minimum, number))), True

    def handle(self, key):
        """Edit the number. Return False if the key is not meant for this field."""
        steps = {"+": 1, "=": 1, "-": -1, "wheelup": 1, "wheeldown": -1, "pageup": 10, "pagedown": -10}
        if len(key) == 1 and key in "0123456789":
            self._text, self._replace = (("" if self._replace else self.text) + key)[:9].lstrip("0") or "0", False
        elif key == "backspace":
            self._text, self._replace = self.text[:-1], False
        elif key == "esc" and self.edited:
            self._text, self._replace = None, True
        elif key in steps:
            self.set((self.number or 0) + steps[key])
        elif key == "tab" and self._presets():
            numbers = [number for _, number in self._presets()]
            self.set(numbers[(numbers.index(self.number) + 1) % len(numbers)] if self.number in numbers else numbers[0])
        else:
            return False
        return True

    def lines(self):
        note = self.problem or (self.describe(self.number) if self.describe else "")
        lines = [[(f"  {self.label} ", BOLD), ("❯ ", ACCENT), (self.text, BOLD), ("█", ACCENT),
                  (f"  {note}", YELLOW if self.problem else DIM)]]
        presets = self._presets()
        if presets:
            parts = [(" " * (len(self.label) + 5), "")]
            for label, number in presets:
                style = BUTTON + (ACCENT + BOLD if number == self.number else "")
                parts += [(f" {label} {number:,} ", style, Click("number", number)), (" ", "")]
            lines.append(parts)
        return [*lines, []]


class EventHandler(logging.Handler):
    def __init__(self, console):
        super().__init__(logging.WARNING)
        self.console = console

    def emit(self, record):
        kind = "ERROR" if record.levelno >= logging.ERROR else "WARNING"
        details = logging.Formatter().formatException(record.exc_info) if record.exc_info else ""
        self.console.add_event(kind, record.getMessage(), details)


class LiveConsole:
    """Redraws one screen in place. The event history is printed when it closes.

    Screen lines are lists of (text, style) parts. A part with a third item, a Click, is a button.
    """

    live = True

    def __init__(self, terminal):
        self.terminal = terminal
        self.events = []
        self._view = lambda size: []
        self._body = list
        # The exit question covers the current menu or spinner, which keeps running underneath.
        self._overlay = None
        self._exit_prompt = None
        self._exiting = False
        self._owner = None
        self._pointer = None
        self._buttons = {}
        self._last_lines = []
        self._last_size = None

    def write(self, text):
        sys.stdout.write(text)
        sys.stdout.flush()

    def size(self):
        return os.get_terminal_size(sys.stdout.fileno())

    def add_event(self, kind, text, details=""):
        self.events.append((datetime.now(), kind, text, details))

    @contextmanager
    def session(self, view):
        """Show view(size) above the menu until the block ends."""
        self._view = view
        handler = EventHandler(self)
        logging.getLogger().addHandler(handler)
        Display.sink = self.add_event
        self.write(f"\x1b[?1049h\x1b[?25l{MOUSE_ON}")
        redraw = asyncio.create_task(self._redraw())
        self._owner = asyncio.current_task()
        loop = asyncio.get_running_loop()

        def on_interrupt(*_):
            if self._exiting:  # Still pressing Ctrl+C while AutoSeller closes: stop at once.
                raise KeyboardInterrupt
            loop.call_soon_threadsafe(self.interrupt)

        previous_handler = signal.signal(signal.SIGINT, on_interrupt)
        try:
            yield self
        except asyncio.CancelledError:
            if not self._exiting:
                raise
            self._owner.uncancel()
            raise ConsoleExit from None
        finally:
            signal.signal(signal.SIGINT, previous_handler)
            redraw.cancel()
            if self._exit_prompt:
                self._exit_prompt.cancel()
            self.write(f"{MOUSE_OFF}\x1b[?25h\x1b[?1049l")
            self.terminal.stop()
            Display.sink = None
            logging.getLogger().removeHandler(handler)
            for when, kind, text, details in self.events:
                Display.print_event(kind, text, when)
                if details:
                    print(details)

    def interrupt(self):
        """Ask before leaving. A second Ctrl+C leaves without waiting for the answer."""
        if self._exit_prompt is None:
            self._exit_prompt = asyncio.create_task(self._confirm_exit())
        else:
            self._leave()

    def _leave(self):
        if not self._exiting:
            self._exiting = True
            self._owner.cancel()
            if self._exit_prompt is not asyncio.current_task():
                self._exit_prompt.cancel()

    async def _confirm_exit(self):
        try:
            answer = await self.choose("Exit AutoSeller?", [
                Option("stay", "No, keep working"),
                Option("exit", "Yes, exit", "the copy being listed now finishes, queued items stay unlisted"),
            ], keys={"esc": "stay"}, help_text="↑↓ move · Enter select · Esc stay · Ctrl+C again exits now")
        finally:
            self._exit_prompt = None
        if answer == "exit":
            self._leave()

    async def _redraw(self):
        while True:
            self.draw()
            await asyncio.sleep(0.1)

    def _event_lines(self, width, rows):
        lines = deque(maxlen=max(0, rows))
        for when, kind, text, _ in self.events[-50:]:
            mark, style = EVENT_MARKS.get(kind, EVENT_MARKS["INFO"])
            first, *rest = textwrap.wrap(clean(text), max(20, width - 14)) or [""]
            lines.append([(f"  {when:%H:%M:%S} ", DIM), (f"{mark} ", style), (first, "")])
            lines.extend([(" " * 13 + part, "")] for part in rest)
        return list(lines)

    def _find_buttons(self, lines):
        """Map (row, click) to the columns where that button is drawn."""
        buttons = {}
        for row, line in enumerate(lines):
            x = 0
            for text, _, *click in line:
                end = x + cells(text)
                if click:
                    buttons[row, click[0]] = buttons.get((row, click[0]), (x,))[0], end
                x = end
        return buttons

    def _button_at(self, x, y):
        return next((click for (row, click), (start, end) in self._buttons.items() if row == y and start <= x < end), None)

    def draw(self):
        size = self.size()
        width, height = size.columns - 1, size.lines
        # When space runs out, keep the menu and the latest message, and drop the top of the item card.
        reserved = 2 if self.events else 0
        lines = [*self._view(size), [], *(self._overlay or self._body)()][-max(1, height - reserved):]
        free = height - len(lines) - 1
        if self.events and free > 0:
            heading = [[("  Recent activity", DIM)]] if free > 3 else []
            lines += [[], *heading, *self._event_lines(width, free - len(heading))]
        self._buttons = self._find_buttons(lines)
        hovered = self._pointer and self._button_at(*self._pointer)
        if hovered:
            row = self._pointer[1]
            lines[row] = [(text, HOVER if click == [hovered] else style) for text, style, *click in lines[row]]

        rendered = [fit(line, width) for line in lines]
        changes = []
        if size != self._last_size:
            changes.append("\x1b[2J")
            self._last_lines, self._last_size = [], size
        # Rewriting only the changed lines in one synchronized update avoids flicker.
        for row, line in enumerate(rendered):
            if row >= len(self._last_lines) or line != self._last_lines[row]:
                changes.append(f"\x1b[{row + 1};1H{line}\x1b[K")
        if len(rendered) < len(self._last_lines):
            changes.append(f"\x1b[{len(rendered) + 1};1H\x1b[J")
        if changes:
            self.write(f"\x1b[?2026h{''.join(changes)}\x1b[?2026l")
            self._last_lines = rendered

    def _read_input(self):
        """Return a key name or a Click, or None when nothing useful has arrived."""
        event = self.terminal.read()
        if event == "interrupt":
            self.interrupt()
            return None
        if not isinstance(event, Mouse):
            return event
        moved = self._pointer != (event.x, event.y)
        self._pointer = event.x, event.y
        if event.action == "click":
            return self._button_at(event.x, event.y)
        if event.action != "move":
            return event.action
        if moved:
            self.draw()
        return None

    async def _next_input(self, until):
        while until is None or not until.is_set():
            for _ in range(50):  # Mouse movement arrives in bursts.
                # While the exit question is open, only it may take input.
                if self._exit_prompt not in (None, asyncio.current_task()):
                    break
                if event := self._read_input():
                    return event
            await asyncio.sleep(0.02)
        return None

    def _discard_input(self):
        while event := self.terminal.read():
            if isinstance(event, Mouse):
                self._pointer = event.x, event.y

    @contextmanager
    def _showing(self, body):
        slot = "_overlay" if asyncio.current_task() is self._exit_prompt else "_body"
        previous = getattr(self, slot)
        setattr(self, slot, body)
        try:
            self.draw()
            yield
        finally:
            setattr(self, slot, previous)

    async def _watch_for_stop(self, stop):
        while await self._next_input(stop) not in ("esc", Click("key", "esc"), None):
            pass
        stop.set()

    @contextmanager
    def busy(self, label, stop=None):
        """Show a spinner while the block runs. `label` may be a function for changing text.

        With a `stop` event, a button and Esc let the user set it.
        """
        def body():
            text = label() if callable(label) else label
            lines = [[(f"  {SPINNER[int(monotonic() * 10) % len(SPINNER)]} ", ACCENT), (text, "")]]
            if stop:
                lines += [[], [("  ", ""), (" Stopping… " if stop.is_set() else " Stop after this item (Esc) ", BUTTON,
                                            Click("key", "esc"))]]
            return lines
        watcher = asyncio.create_task(self._watch_for_stop(stop)) if stop else None
        try:
            with self._showing(body):
                yield
        finally:
            if watcher:
                watcher.cancel()

    async def choose(self, title, options, *, field=None, keys=None, until=None, help_text=None):
        """Return the chosen value, or None if the `until` event is set first.

        `title`, `options` and `field` may be functions, so that the menu follows changes while it is open. Typed
        numbers go to `field`. `keys` maps more keys, such as "left" or "p", to values. A value that is a function is called, and
        the menu stays open.
        """
        keys = keys or {}
        selected, shown, number = 0, [], None
        settled_at = monotonic() + SETTLE_SECONDS

        def body():
            nonlocal selected, shown, number, settled_at
            before = shown[selected].value if shown else None
            shown = options() if callable(options) else options
            number = field() if callable(field) else field
            values = [option.value for option in shown]
            if before in values:
                selected = values.index(before)
            elif before is not None:
                # Another option has just taken this place, so a key pressed for the old one must not select it.
                selected = min(selected, len(shown) - 1)
                settled_at = monotonic() + SETTLE_SECONDS
            size = self.size()
            room = max(10, size.lines - len(self._view(size)) - 9)
            first = min(max(0, selected - room // 2), max(0, len(shown) - room))
            heading = [("  ", "")]
            for key, label in (("left", " ← Earlier "), ("right", " Next → ")):
                if key in keys:
                    heading += [(label, BUTTON, Click("key", key)), (" ", "")]
            heading.append((title() if callable(title) else title, BOLD))
            lines = [heading, [], *(number.lines() if number else ())]
            for index, option in enumerate(shown[first:first + room], first):
                active = index == selected
                style = DIM if not option.enabled else ACCENT + BOLD if active else ""
                button = (Click("option", index),) if option.enabled else ()
                lines.append([("  ", ""), ("❯ " if active else "  ", ACCENT, *button), (option.label, style, *button),
                              (f"  {option.hint} " if option.hint else " ", DIM, *button)])
            hints = help_text or " · ".join((
                "↑↓ Enter or mouse", *(("type a number", "+ − adjust", "Tab suggestions") if number else ()),
                *(("←→ browse",) if "left" in keys or "right" in keys else ()), "Ctrl+C exit"))
            hidden = len(shown) - room
            return [*lines, [(f"    {hidden} more", DIM)] if hidden > 0 else [], [(f"  {hints}", DIM)]]

        self._discard_input()
        with self._showing(body):
            if number:
                number.select()
            while event := await self._next_input(until):
                if isinstance(event, Click) and event.kind == "key":
                    event = event.value
                if isinstance(event, Click) and event.kind == "number":
                    number.set(event.value)
                    selected = 0
                elif event == "enter" or isinstance(event, Click):
                    if monotonic() < settled_at:
                        settled_at = monotonic() + SETTLE_SECONDS
                        continue
                    selected = selected if event == "enter" else event.value
                    if shown[selected].enabled:
                        if not callable(shown[selected].value):
                            return shown[selected].value
                        shown[selected].value()
                elif event in ("up", "down") or (event in ("wheelup", "wheeldown") and not number):
                    step = -1 if event in ("up", "wheelup") else 1
                    enabled = [index for index, option in enumerate(shown) if option.enabled] or [selected]
                    ahead = [index for index in enabled if (index - selected) * step > 0]
                    selected = ahead[0 if step > 0 else -1] if ahead else enabled[0 if step > 0 else -1]
                elif number and number.handle(event):
                    # Enter after typing a number must use that number, not another selected action.
                    selected = 0
                elif event.lower() in keys:
                    if not callable(keys[event.lower()]):
                        return keys[event.lower()]
                    keys[event.lower()]()
                self.draw()
        return None

    async def ask_number(self, title, field):
        """Return the number from `field`, or None when cancelled."""
        def options():
            return [Option("confirm", "Continue", field.problem, not field.problem), Option("cancel", "Cancel")]
        answer = await self.choose(title, options, field=field, keys={"esc": "cancel"})
        return field.number if answer == "confirm" else None


class PlainConsole:
    """Typed prompts for consoles without key input, such as an IDE output window."""

    live = False

    def __init__(self):
        self._view = lambda size: []

    @contextmanager
    def session(self, view):
        self._view = view
        yield self

    @contextmanager
    def busy(self, label, stop=None):
        yield

    @staticmethod
    async def _read(prompt, until=None):
        answer = asyncio.create_task(aioconsole.ainput(prompt))
        changed = asyncio.create_task((until or asyncio.Event()).wait())
        try:
            await asyncio.wait((answer, changed), return_when=asyncio.FIRST_COMPLETED)
            return None if changed.done() else answer.result().strip()
        finally:
            for task in (answer, changed):
                task.cancel()
            await asyncio.gather(answer, changed, return_exceptions=True)

    @staticmethod
    def _print(lines):
        for line in lines:
            print("".join(clean(text) for text, *_ in line))

    async def choose(self, title, options, *, field=None, keys=None, until=None, help_text=None):
        browse = {symbol: keys[key] for symbol, key in (("<", "left"), (">", "right")) if keys and key in keys}
        self._print(self._view(None))
        while True:
            current = options() if callable(options) else options
            number = field() if callable(field) else field
            print(f"\n  {title() if callable(title) else title}")
            if number:
                self._print(number.lines())
            for index, option in enumerate(current, 1):
                print(f"  [{index}] {clean(option.label)}{f' ({option.hint})' if option.hint else ''}")
            notes = [*([f"={number.minimum} sets the number"] if number else ()), *(["< > browse"] if browse else ())]
            answer = await self._read(f"{' · '.join(notes)}\n> " if notes else "> ", until)
            if answer is None:
                return None
            if answer in browse:
                return browse[answer]
            if number and answer.startswith("=") and answer[1:].strip().isdecimal():
                number.set(int(answer[1:]))
            elif answer.isdecimal() and 1 <= int(answer) <= len(current) and current[int(answer) - 1].enabled:
                value = current[int(answer) - 1].value
                if not callable(value):
                    return value
                value()
            else:
                Display.error(f"Enter a number from 1 to {len(current)} for an available action")

    async def ask_number(self, title, field):
        self._print([[(f"  {title}", "")], *field.lines()])
        while answer := await self._read(f"{field.label} (empty to cancel): "):
            if answer.isdecimal() and field.minimum <= int(answer) <= field.maximum:
                return int(answer)
            Display.error(f"Enter a number from {field.minimum:,} to {field.maximum:,}")
        return None


def create_console():
    if sys.stdin.isatty() and sys.stdout.isatty():
        terminal = Terminal()
        if terminal.start():
            return LiveConsole(terminal)
    return PlainConsole()
