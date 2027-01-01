"""The live console: one screen that is redrawn in place, with buttons, fields and pictures."""
import asyncio
import logging
import os
import signal
import sys
import textwrap
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from itertools import takewhile
from time import monotonic

from core.console.fields import TextField
from core.console.parts import (ACCENT, BOLD, BUTTON, DIM, GREEN, HOVER, RED, YELLOW, Area, Click, ConsoleExit, Mouse,
                                Option, cells, clean, fit)
from core.display import Display
from core.graphics.picture import BASIC_BLOCKS, BLOCKS, Pixels

# Report every mouse movement, with coordinates in the SGR format.
MOUSE_ON, MOUSE_OFF = "\x1b[?1003h\x1b[?1006h", "\x1b[?1006l\x1b[?1003l"
EVENT_MARKS = {"SUCCESS": ("✓", GREEN), "ERROR": ("✗", RED), "WARNING": ("!", YELLOW),
               "SKIPPING": ("–", DIM), "INFO": ("•", DIM)}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# The fonts of the classic Windows console lack these characters, or show them only sometimes.
CLASSIC_SYMBOLS = str.maketrans("❯✓✗━▁▂▃▅▆▇", "►√×─__▄▄▄█")
# A held key or a double click on one item must not act on the next one.
SETTLE_SECONDS = 0.3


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

    Screen lines are lists of (text, style) parts. A third item makes a part a button (Click), a picture (Pixels)
    or an Area.
    """

    live = True

    def __init__(self, terminal):
        self.terminal = terminal
        self.events = []
        # Tasks whose questions cover the menu or spinner, the last one on top. What is underneath keeps running.
        self._prompts = []
        # What to draw, separately for each of these tasks. None stands for the menu underneath.
        self._screens = {}
        self._bodies = {}
        self._exit_prompt = None
        self._unread = None
        self._exiting = False
        self._owner = None
        self._pointer = None
        self._pointed = None
        self._buttons = {}
        self._last_lines = []
        self._last_parts = []
        self._last_size = None

    def write(self, text):
        sys.stdout.write(text.translate(CLASSIC_SYMBOLS) if self.terminal.classic else text)
        sys.stdout.flush()

    @property
    def picture_options(self):
        """What core.graphics.picture.render should use in this terminal."""
        return {"graphics": self.terminal.graphics, "blocks": BASIC_BLOCKS if self.terminal.classic else BLOCKS}

    def size(self):
        return os.get_terminal_size(sys.stdout.fileno())

    def add_event(self, kind, text, details=""):
        self.events.append((datetime.now(), kind, text, details))

    @property
    def _slot(self):
        """The running task if it asks a question above the menu, otherwise None."""
        task = asyncio.current_task()
        return task if task in self._prompts else None

    def _topmost(self, table, default):
        return next((table[slot] for slot in (*reversed(self._prompts), None) if slot in table), default)

    def _view(self, size):
        return self._topmost(self._screens, (lambda size: [], True))[0](size)

    @contextmanager
    def _replacing(self, table, value):
        slot = self._slot
        previous = table.get(slot)
        table[slot] = value
        try:
            yield
        finally:
            if previous is None:
                del table[slot]
            else:
                table[slot] = previous

    @contextmanager
    def screen(self, view, messages=True):
        """Show view(size) above the menu, and the latest messages below it, until the block ends."""
        with self._replacing(self._screens, (view, messages)):
            yield

    @contextmanager
    def session(self, view=lambda size: []):
        """Take over the terminal until the block ends."""
        self._screens[None] = view, True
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
            for prompt in self._prompts:
                prompt.cancel()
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
            self._prompts.append(self._exit_prompt)
        else:
            self.leave()

    async def interject(self, question):
        """Ask something above whatever is on screen, and return the answer."""
        prompt = asyncio.create_task(question)
        # The question about leaving always stays on top.
        self._prompts.insert(len(self._prompts) - (self._exit_prompt is not None), prompt)
        try:
            return await prompt
        finally:
            prompt.cancel()
            if prompt in self._prompts:
                self._prompts.remove(prompt)

    def leave(self):
        """Close the program without another question."""
        if not self._exiting:
            self._exiting = True
            self._owner.cancel()
            if self._exit_prompt not in (None, asyncio.current_task()):
                self._exit_prompt.cancel()

    async def _confirm_exit(self):
        try:
            answer = await self.choose("Exit AutoSeller?", [
                Option("stay", "No, keep working"),
                Option("exit", "Yes, exit", "the copy being listed now finishes, queued items stay unlisted"),
            ], keys={"esc": "stay"}, help_text="↑↓ move · Enter select · Esc stay · Ctrl+C again exits now")
        finally:
            self._prompts.remove(self._exit_prompt)
            self._exit_prompt = None
        if answer == "exit":
            self.leave()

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
            for text, _, *extra in line:
                end = x + cells(text)
                if extra and isinstance(extra[0], Click):
                    buttons[row, extra[0]] = buttons.get((row, extra[0]), (x,))[0], end
                x = end
        return buttons

    @staticmethod
    def _render(line, width, x=0):
        """Return what to write for a line from column `x`. Pictures come last, because text erases what it covers."""
        output = f"{fit(line, width - x)}\x1b[K"
        for text, _, *extra in line:
            if extra and isinstance(extra[0], Pixels) and x + cells(text) <= width:
                output += f"\x1b[{x + 1}G{extra[0].data}"
            x += cells(text)
        return output

    def _button_at(self, x, y):
        return next((click for (row, click), (start, end) in self._buttons.items() if row == y and start <= x < end), None)

    def pointed_column(self, name):
        """Return which column of the area is under the mouse, or None."""
        return self._pointed[1] if self._pointed and self._pointed[0] == name else None

    def _find_pointed(self, lines):
        x = 0
        if self._pointer and self._pointer[1] < len(lines):
            for text, _, *extra in lines[self._pointer[1]]:
                inside = self._pointer[0] - x
                if 0 <= inside < cells(text) and extra and isinstance(extra[0], Area):
                    return extra[0].name, extra[0].column + inside
                x += cells(text)
        return None

    def _compose(self, size):
        width, height = size.columns - 1, size.lines
        view, messages = self._topmost(self._screens, (lambda size: [], True))
        messages = messages and bool(self.events)
        # When space runs out, keep the menu and the latest message. Blank lines go first, those of the menu last, and
        # then the top of the item card.
        above, below = list(view(size)), [[], *self._topmost(self._bodies, list)()]
        room = max(1, height - (2 if messages else 0))
        while [] in above and len(above) + len(below) > room:
            above.remove([])
        while [] in below and len(above) + len(below) > room:
            below.reverse()
            below.remove([])
            below.reverse()
        lines = [*above, *below][-room:]
        free = height - len(lines) - 1
        if messages and free > 0:
            heading = [[("  Recent activity", DIM)]] if free > 3 else []
            lines += [[], *heading, *self._event_lines(width, free - len(heading))]
        return lines

    def draw(self):
        size = self.size()
        width = size.columns - 1
        lines = self._compose(size)
        before, self._pointed = self._pointed, self._find_pointed(lines)
        if self._pointed != before:  # The view may show what is under the mouse.
            lines = self._compose(size)
        self._buttons = self._find_buttons(lines)
        hovered = self._pointer and self._button_at(*self._pointer)
        if hovered:
            row = self._pointer[1]
            lines[row] = [(text, HOVER if extra == [hovered] else style, *extra) for text, style, *extra in lines[row]]

        rendered = [self._render(line, width) for line in lines]
        changes = []
        if size != self._last_size:
            changes.append("\x1b[2J")
            self._last_lines, self._last_parts, self._last_size = [], [], size
        # Rewriting only what has changed in one synchronized update avoids flicker.
        for row, line in enumerate(rendered):
            if row >= len(self._last_lines):
                changes.append(f"\x1b[{row + 1};1H{line}")
            elif line != self._last_lines[row]:
                # Leave the unchanged start of the line alone. It may hold a picture, which takes long to draw.
                same = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], zip(self._last_parts[row], lines[row])))
                x = sum(cells(text) for text, *_ in lines[row][:same])
                if x <= width:
                    changes.append(f"\x1b[{row + 1};{x + 1}H{self._render(lines[row][same:], width, x)}")
        if len(rendered) < len(self._last_lines):
            changes.append(f"\x1b[{len(rendered) + 1};1H\x1b[J")
        if changes:
            self.write(f"\x1b[?2026h{''.join(changes)}\x1b[?2026l")
        self._last_lines, self._last_parts = rendered, lines

    def _read_input(self):
        """Return a key name or a Click, or None when nothing useful has arrived."""
        event, self._unread = self._unread or self.terminal.read(), None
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
                # Only the question on top may take input.
                if self._prompts and self._prompts[-1] is not asyncio.current_task():
                    break
                if event := self._read_input():
                    return event
            await asyncio.sleep(0.02)
        return None

    def _discard_input(self):
        while event := self.terminal.read():
            if isinstance(event, Mouse):
                self._pointer = event.x, event.y

    def _take_typed(self, field):
        """Give the rest of a pasted text to the field at once, without drawing after each character."""
        while (event := self.terminal.read()) is not None:
            if not isinstance(event, str) or not field.handle(event):
                self._unread = event
                return

    @contextmanager
    def _showing(self, body):
        with self._replacing(self._bodies, body):
            self.draw()
            yield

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

    async def choose(self, title, options, *, field=None, keys=None, until=None, help_text=None, start=None):
        """Return the chosen value, or None if the `until` event is set first. `start` is the value selected at first.

        `title`, `options` and `field` may be functions, so that the menu follows changes while it is open. Typed
        numbers go to `field`, and the up arrow on the first option leads to its presets. `keys` maps more keys, such as "left" or "p", to values. A value that is a function is called, and
        the menu stays open.
        """
        keys = keys or {}
        shown, number = options() if callable(options) else options, None
        selected = next((index for index, option in enumerate(shown) if option.value == start), 0)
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
            if text_input and self._can_paste:
                lines[-1:] = [[], [("  ", ""), (" Paste (Ctrl+V) ", BUTTON, Click("key", "paste"))], []]
            for index, option in enumerate(shown[first:first + room], first):
                active = index == selected and not (number and number.picking)
                style = DIM if not option.enabled else ACCENT + BOLD if active else ""
                button = (Click("option", index),) if option.enabled else ()
                lines.append([("  ", ""), ("❯ " if active else "  ", ACCENT, *button), (option.label, style, *button),
                              (f"  {option.hint} " if option.hint else " ", DIM, *button)])
            picking = number and number.picking
            hints = help_text or " · ".join((
                "←→ choose a price · Enter or ↓ back to the menu" if picking else "↑↓ Enter or mouse",
                *(("type or paste", "Esc clear") if text_input else ("type a number", "+ − adjust") if number else ()),
                *(("↑ suggested prices",) if number and number.presets and not picking else ()),
                *(("←→ browse",) if not picking and ("left" in keys or "right" in keys) else ()), "Ctrl+C exit"))
            hidden = len(shown) - room
            return [*lines, [(f"    {hidden} more", DIM)] if hidden > 0 else [], [(f"  {hints}", DIM)]]

        text_input = isinstance(field, TextField)
        self._discard_input()
        with self._showing(body):
            if number:
                number.select()
            while event := await self._next_input(until):
                # Checked before buttons become keys, because "Earlier" and "Next" always change the page.
                picked = {"left": -1, "right": 1}.get(event) if number and number.picking else None
                if isinstance(event, Click) and event.kind == "key":
                    event = event.value
                if picked:
                    number.pick(picked)
                elif event == "paste":
                    if text_input and self._can_paste:
                        number.insert(self.terminal.clipboard())
                elif isinstance(event, Click) and event.kind == "number":
                    number.set(event.value)
                    selected, number.picking = 0, False
                elif event == "enter" and number and number.picking:
                    # A held Enter must not go on to press the option.
                    selected, number.picking, settled_at = 0, False, monotonic() + SETTLE_SECONDS
                elif event == "enter" or isinstance(event, Click):
                    if monotonic() < settled_at:
                        settled_at = monotonic() + SETTLE_SECONDS
                        continue
                    selected = selected if event == "enter" else event.value
                    if number:
                        number.picking = False
                    if shown[selected].enabled:
                        if not callable(shown[selected].value):
                            return shown[selected].value
                        shown[selected].value()
                elif event in ("up", "down") or (event in ("wheelup", "wheeldown") and not number):
                    step = -1 if event in ("up", "wheelup") else 1
                    ahead = [index for index, option in enumerate(shown) if option.enabled and (index - selected) * step > 0]
                    if number and number.picking:
                        number.picking = step < 0
                    elif ahead:
                        selected = ahead[0 if step > 0 else -1]
                    elif step < 0 and number and number.presets:
                        number.picking = True
                elif number and number.handle(event):
                    # Enter after typing a number must use that number, not another selected action.
                    selected = 0
                    if text_input:
                        self._take_typed(number)
                elif event.lower() in keys:
                    if not callable(keys[event.lower()]):
                        return keys[event.lower()]
                    keys[event.lower()]()
                self.draw()
        return None

    @property
    def _can_paste(self):
        return hasattr(self.terminal, "clipboard")

    async def _ask(self, title, field, cancel, until=None):
        def options():
            return [Option("confirm", "Continue", field.problem, not field.problem), Option("cancel", cancel)]
        # Esc also clears the field, so pressing it once too often must not close the program.
        keys = {} if cancel == "Exit" else {"esc": "cancel"}
        return await self.choose(title, options, field=field, keys=keys, until=until) == "confirm"

    async def ask_number(self, title, field):
        """Return the number from `field`, or None when cancelled."""
        return field.number if await self._ask(title, field, "Cancel") else None

    async def ask_text(self, title, field, *, cancel="Cancel", until=None):
        """Return the text from `field`, or None when cancelled or when the `until` event is set."""
        return field.text if await self._ask(title, field, cancel, until) else None

    async def read(self, title, lines, *, keys=None, tabs=(), tab=None):
        """Show lines(width) the user can scroll through, and return the value of the key that closes them.

        `tabs` are (key, label) pairs drawn as buttons, and `tab` is the key of the open one. Esc and Enter return None.
        """
        top, room = 0, 1

        def body():
            nonlocal top, room
            size = self.size()
            rows = lines(size.columns - 5)
            room = max(3, size.lines - len(self._view(size)) - 9)
            top = max(0, min(top, len(rows) - room))
            buttons = [part for key, label in (*tabs, ("esc", "Back (Esc)"))
                       for part in ((f" {label} ", BUTTON + (ACCENT + BOLD if key == tab else ""), Click("key", key)),
                                    (" ", ""))]
            place = f"{top + 1}–{min(top + room, len(rows))} of {len(rows)}" if len(rows) > room else ""
            return [[("  ", ""), *buttons], [], [("  ", ""), (title, BOLD)], [],
                    *([("  ", ""), *row] for row in rows[top:top + room]), [],
                    [(f"  {place}{' · ' if place else ''}↑↓ PgUp PgDn or wheel scroll · Ctrl+C exit", DIM)]]

        steps = {"up": -1, "down": 1, "wheelup": -3, "wheeldown": 3}
        self._discard_input()
        with self._showing(body):
            while event := await self._next_input(None):
                name = event.value if isinstance(event, Click) else event
                if name in ("esc", "enter"):
                    return None
                if keys and str(name).lower() in keys:
                    return keys[name.lower()]
                top += steps.get(name, {"pageup": -room, "pagedown": room}.get(name, 0))
                self.draw()
