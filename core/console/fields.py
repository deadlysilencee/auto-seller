"""Input lines for numbers and texts."""
from core.console.parts import ACCENT, BOLD, BUTTON, DIM, HOVER, YELLOW, Click, clean

# The longest text a field takes. A Roblox cookie has about 1,000 characters.
TEXT_LIMIT = 8000


class NumberField:
    """An input line for a whole number. Until the user edits it, it follows `source`."""

    def __init__(self, label, source, minimum, maximum=999_999_999, presets=(), describe=None):
        self.label = label
        self.source = source if callable(source) else lambda: source
        self.minimum = minimum
        self.maximum = maximum
        self._presets = presets if callable(presets) else lambda: presets
        self._picking = False
        self.describe = describe
        self._text = None  # None until the user edits the number
        self._replace = True  # The next digit starts a new number, like typing over selected text.

    @property
    def presets(self):
        """(label, number) pairs, from the highest number to the lowest."""
        return self._presets()

    @property
    def picking(self):
        """Whether the arrow keys choose one of the presets now."""
        return self._picking and bool(self.presets)

    @picking.setter
    def picking(self, value):
        self._picking = value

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
        """Make the next digit start a new number, and the arrow keys move through the menu."""
        self._replace, self._picking = True, False

    def pick(self, step):
        """Take the next preset on the right (1) or on the left (-1), and stop at the ends."""
        numbers = [number for _, number in self.presets]
        if self.number in numbers:
            index = numbers.index(self.number) + step
        else:  # Start from the place the typed number would have between the presets.
            index = sum(number > (self.number or 0) for number in numbers) - (step < 0)
        self.set(numbers[min(max(index, 0), len(numbers) - 1)])

    def set(self, number):
        self._text, self._replace = str(min(self.maximum, max(self.minimum, number))), True

    def handle(self, key):
        """Edit the number. Return False if the key is not meant for this field."""
        steps = {"+": 1, "=": 1, "-": -1, "wheelup": 1, "wheeldown": -1, "pageup": 10, "pagedown": -10}
        if len(key) == 1 and key in "0123456789":
            self._text, self._replace = (("" if self._replace else self.text) + key)[:9].lstrip("0") or "0", False
            self._picking = False
        elif key == "backspace":
            self._text, self._replace, self._picking = self.text[:-1], False, False
        elif key == "esc" and (self.edited or self.picking):
            self._text, self._replace, self._picking = None, True, False
        elif key in steps:
            self.set((self.number or 0) + steps[key])
        elif key == "tab" and self.presets:
            numbers = [number for _, number in self.presets]
            self.set(numbers[(numbers.index(self.number) + 1) % len(numbers)] if self.number in numbers else numbers[0])
        else:
            return False
        return True

    def lines(self):
        note = self.problem or (self.describe(self.number) if self.describe else "")
        lines = [[(f"  {self.label} ", BOLD), ("❯ ", ACCENT), (self.text, BOLD), ("█", ACCENT),
                  (f"  {note}", YELLOW if self.problem else DIM)]]
        if self.presets:
            parts = [(" " * (len(self.label) + 3), ""), ("❯ " if self.picking else "  ", ACCENT)]
            for label, number in self.presets:
                style = BUTTON if number != self.number else HOVER if self.picking else BUTTON + ACCENT + BOLD
                parts += [(f" {label} {number:,} ", style, Click("number", number)), (" ", "")]
            lines.append(parts)
        return [*lines, []]


class TextField:
    """An input line for text. `check` describes what is wrong with the text. A secret stays hidden on screen."""

    presets, picking = (), False

    def __init__(self, label, text="", *, secret=False, check=None):
        self.label = label
        self.secret = secret
        self._check = check or (lambda text: "")
        self._initial = self._text = text

    @property
    def text(self):
        return self._text.strip()

    @property
    def problem(self):
        return self._check(self.text)

    def select(self):
        """Nothing to select: typing always adds to the text."""

    def insert(self, text):
        self._text = (self._text + clean(text.strip()))[:TEXT_LIMIT]

    def handle(self, key):
        """Edit the text. Return False if the key is not meant for this field."""
        if len(key) == 1 and key.isprintable():
            self._text = (self._text + key)[:TEXT_LIMIT]
        elif key == "backspace":
            self._text = self._text[:-1]
        elif key == "esc" and self._text != self._initial:
            self._text = self._initial
        else:
            return False
        return True

    def lines(self):
        shown = self._text if len(self._text) <= 60 else f"…{self._text[-59:]}"
        if self.secret and self._text:
            shown = f"{'•' * min(20, len(self._text))} {len(self._text)} characters "
        return [[(f"  {self.label} ", BOLD), ("❯ ", ACCENT), (shown, BOLD), ("█", ACCENT)], []]
