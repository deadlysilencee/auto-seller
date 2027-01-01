from datetime import datetime

from rgbprint import Color

__all__ = ("BaseColors", "Display")


class BaseColors:
    main = Color(205, 0, 236)
    timestamp = Color(190, 190, 190)
    info = Color(127, 127, 127)
    success = Color(0, 255, 0)
    skipping = Color(110, 110, 110)
    error = Color(255, 0, 0)
    reset = Color.reset


class Display:
    # The live console takes over messages here while it owns the screen.
    sink = None

    @staticmethod
    def print_event(kind: str, text: str, when: datetime) -> None:
        color = getattr(BaseColors, kind.lower(), BaseColors.info)
        print(f"{BaseColors.timestamp}{when:%Y-%m-%d %H:%M:%S} > {color}{kind}{BaseColors.reset} | {text}")

    @classmethod
    def _show(cls, kind: str, text: str) -> None:
        if cls.sink is None:
            cls.print_event(kind, text, datetime.now())
        else:
            cls.sink(kind, text)

    @classmethod
    def info(cls, text: str) -> None:
        cls._show("INFO", text)

    @classmethod
    def success(cls, text: str) -> None:
        cls._show("SUCCESS", text)

    @classmethod
    def error(cls, text: str) -> None:
        cls._show("ERROR", text)

    @classmethod
    def skipping(cls, text: str) -> None:
        cls._show("SKIPPING", text)
