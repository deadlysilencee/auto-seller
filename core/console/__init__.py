"""Everything the screens need from the console. Import it from here, not from the modules inside."""
import sys

from core.console.fields import NumberField, TextField
from core.console.live import EVENT_MARKS, LiveConsole
from core.console.parts import (ACCENT, BOLD, BUTTON, DIM, GREEN, HOVER, RED, YELLOW, Area, Click, ConsoleExit, Mouse,
                                Option, cells, clean, pad)
from core.console.plain import PlainConsole
from core.console.terminal import Terminal

__all__ = ("ACCENT", "BOLD", "BUTTON", "DIM", "EVENT_MARKS", "GREEN", "HOVER", "RED", "YELLOW", "Area", "Click",
           "ConsoleExit", "LiveConsole", "Mouse", "NumberField", "Option", "PlainConsole", "Terminal", "TextField", "cells",
           "clean", "create_console", "pad")


def create_console():
    if sys.stdin.isatty() and sys.stdout.isatty():
        terminal = Terminal()
        if terminal.start():
            return LiveConsole(terminal)
    return PlainConsole()
