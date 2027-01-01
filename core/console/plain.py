"""The fallback for consoles that cannot redraw the screen: questions are printed, and answers are typed."""
import asyncio
from contextlib import contextmanager

import aioconsole

from core.console.parts import Option, clean
from core.display import Display


class PlainConsole:
    """Typed prompts for consoles without key input, such as an IDE output window."""

    live = False

    def __init__(self):
        self._view = lambda size: []

    @contextmanager
    def session(self, view=lambda size: []):
        with self.screen(view):
            yield self

    @contextmanager
    def screen(self, view, messages=True):
        previous, self._view = self._view, view
        try:
            yield
        finally:
            self._view = previous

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

    async def choose(self, title, options, *, field=None, keys=None, until=None, help_text=None, start=None):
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

    async def ask_text(self, title, field, *, cancel="Cancel", until=None):
        self._print([*self._view(None), [(f"  {title}", "")]])
        while (answer := await self._read(f"{field.label} (type - to {cancel.lower()}): ", until)) not in (None, "-"):
            field.insert(answer)
            if not field.problem:
                return field.text
            Display.error(field.problem)
            field.handle("esc")
        return None

    async def read(self, title, lines, *, keys=None, tabs=(), tab=None):
        """Print the lines, then ask for one of the tabs."""
        self._print([[(f"  {title}", "")], [], *lines(100)])
        answer = await self.choose("Show", [*(Option(key, label) for key, label in tabs), Option("esc", "Back")])
        return (keys or {}).get(answer)
