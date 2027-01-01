"""What console lines consist of: styles, parts that react to the mouse, and how much room a text takes."""
import unicodedata
from typing import NamedTuple

from core.display import BaseColors

BOLD = "\x1b[1m"
RESET = "\x1b[0m"
ACCENT = str(BaseColors.main)
DIM = str(BaseColors.info)
GREEN = str(BaseColors.success)
RED = str(BaseColors.error)
YELLOW = "\x1b[38;2;255;190;0m"
BUTTON = "\x1b[48;2;50;50;50m"
HOVER = "\x1b[1;38;2;255;255;255;48;2;125;0;145m"


class ConsoleExit(Exception):
    """The user confirmed leaving the program with Ctrl+C."""


class Option(NamedTuple):
    value: str
    label: str
    hint: str = ""
    enabled: bool = True


class Mouse(NamedTuple):
    action: str  # move, click, paste (right button), wheelup or wheeldown
    x: int
    y: int


class Click(NamedTuple):
    """A click on a button: ("option", position), ("number", value) or ("key", name)."""
    kind: str
    value: object


class Area(NamedTuple):
    """A part of a chart that reacts to the mouse without a click. `column` is its place in the whole area."""
    name: str
    column: int = 0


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
