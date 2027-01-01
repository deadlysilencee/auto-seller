import asyncio
import io
import logging
import os
import signal
import unittest
from contextlib import redirect_stdout
from functools import partial
from unittest.mock import Mock, patch

from core.console import BOLD, HOVER, Area, ConsoleExit, LiveConsole, Mouse, NumberField, Option, Terminal, TextField
from core.console.parts import fit
from core.console.terminal import parse_input
from core.display import Display
from core.graphics.picture import BASIC_BLOCKS

if os.name == "nt":
    from core.console.terminal import _Key, _Record


class ScriptedTerminal:
    """Returns one event per poll, with a gap after each so that stale-input cleanup does not eat the script."""
    def __init__(self, *events):
        self.events = list(events)
        self.gap = True
        self.graphics, self.classic = None, False
        self.stop = Mock()

    def read(self):
        self.gap = not self.gap
        if self.gap is False or not self.events:
            return None
        event = self.events.pop(0)
        return event() if callable(event) else event


class FakeConsole(LiveConsole):
    def __init__(self, *keys, columns=100, lines=40):
        super().__init__(ScriptedTerminal(*keys))
        self.output = []
        self.dimensions = os.terminal_size((columns, lines))

    def write(self, text):
        self.output.append(text)

    def size(self):
        return self.dimensions


OPTIONS = [Option("a", "First"), Option("b", "Second", enabled=False), Option("c", "Third")]


class ConsoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settle = patch("core.console.live.SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)

    async def choose(self, *events, options=OPTIONS, **settings):
        console = FakeConsole(*events)
        return await asyncio.wait_for(console.choose("Pick", options, **settings), 2), console

    async def test_arrows_skip_disabled_options_and_stop_at_the_ends(self):
        for keys, expected in ((["enter"], "a"), (["down", "enter"], "c"), (["up", "enter"], "a"),
                               (["down", "down", "enter"], "c"), (["down", "up", "up", "enter"], "a"),
                               (["wheelup", "enter"], "a"), (["wheeldown", "wheeldown", "x", "2", "enter"], "c")):
            with self.subTest(keys=keys):
                self.assertEqual((await self.choose(*keys))[0], expected)

    async def test_classic_console_gets_only_symbols_of_its_fonts(self):
        terminal = ScriptedTerminal()
        console = LiveConsole(terminal)
        with patch("sys.stdout") as output:
            console.write("❯ ✓ ▁▅█")
            terminal.classic = True
            console.write("❯ ✓ ✗ ▁▂▃▄▅▆▇█")
        self.assertEqual([call.args[0] for call in output.write.call_args_list], ["❯ ✓ ▁▅█", "► √ × __▄▄▄▄██"])
        self.assertEqual(console.picture_options, {"graphics": None, "blocks": BASIC_BLOCKS})

    async def test_view_learns_at_once_which_column_is_under_the_mouse(self):
        console = FakeConsole()

        def view(size):
            column = console.pointed_column("chart")
            return [[("Title", "")], [("ab ", ""), ("cde", "", Area("chart", 4)), ("fg", "")], [(f"column {column}", "")]]
        with console.screen(view):
            for x, y, shown in ((3, 1, 4), (5, 1, 6), (6, 1, None), (2, 1, None), (4, 0, None), (4, 30, None)):
                console._pointer = x, y
                console.draw()
                self.assertEqual(console._last_lines[2], f"column {shown}\x1b[K")
        self.assertIsNone(console.pointed_column("other"))

    async def test_only_the_changed_end_of_a_line_is_written(self):
        console = FakeConsole()
        end = ["old"]
        with console.screen(lambda size: [[("日本 ", ""), (end[0], BOLD)]]):
            for end[0], written in (("old", "\x1b[1;1H日本 \x1b[1mold\x1b[0m\x1b[K"), ("new", "\x1b[1;6H\x1b[1mnew\x1b[0m\x1b[K")):
                console.draw()
                self.assertIn(written, console.output[-1])
            self.assertNotIn("日本", console.output[-1])

    async def test_blank_lines_give_way_before_the_header(self):
        console = FakeConsole()
        shown = []
        console._find_buttons = lambda lines: shown.append(["".join(text for text, *_ in line) for line in lines]) or {}

        def draw(*heights):
            shown.clear()
            for height in heights:
                console.dimensions = os.terminal_size((80, height))
                console.draw()
            return shown
        view = [[], [("Header", "")], [], [("Card", "")], []]
        menu = [[("Question", "")], [], [("Answer", "")], [], [("Hint", "")]]
        with console.screen(lambda size: list(view)):
            self.assertEqual(draw(8, 5, 3, 2), [
                ["", "Header", "", "Card", "", ""], ["Header", "", "Card", "", ""], ["Header", "Card", ""], ["Header", "Card"]])
            with console._replacing(console._bodies, lambda: list(menu)):
                self.assertEqual(draw(8, 7, 6, 5, 4), [
                    ["Header", "Card", "", "Question", "", "Answer", "", "Hint"],
                    ["Header", "Card", "", "Question", "", "Answer", "Hint"],
                    ["Header", "Card", "", "Question", "Answer", "Hint"],
                    ["Header", "Card", "Question", "Answer", "Hint"], ["Card", "Question", "Answer", "Hint"]])

    async def test_held_enter_does_not_confirm_the_next_menu(self):
        console = FakeConsole("enter", "enter")
        with patch("core.console.live.SETTLE_SECONDS", 5):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(console.choose("Pick", OPTIONS), 0.3)
        self.assertFalse(console.terminal.events)

    async def test_pasting_by_key_button_and_right_click(self):
        for paste in ("paste", Mouse("paste", 0, 0), Mouse("click", 5, 5)):
            with self.subTest(paste=paste):
                console = FakeConsole(paste, "enter")
                console.terminal.clipboard = lambda: " https://example.com \r\n"
                self.assertEqual(await asyncio.wait_for(console.ask_text("Address", TextField("URL")), 2), "https://example.com")

    async def test_question_about_leaving_stays_above_other_questions(self):
        console = FakeConsole()
        below = asyncio.create_task(console.choose("Menu", OPTIONS))
        await asyncio.sleep(0.05)
        console.interrupt()
        question = asyncio.create_task(console.interject(console.choose("Question", OPTIONS)))
        await asyncio.sleep(0.05)
        for title, key in (("Exit AutoSeller?", "esc"), ("Question", "enter"), ("Menu", "enter")):
            console.draw()
            self.assertIn(title, "".join(console._last_lines))
            console.terminal.events.append(key)
            await asyncio.sleep(0.15)
        self.assertEqual((question.result(), below.result()), ("a", "a"))

    async def test_escape_cancels_a_question_but_never_exits(self):
        self.assertIsNone(await asyncio.wait_for(FakeConsole("esc").ask_text("Name", TextField("Name")), 2))
        console = FakeConsole("x", "esc", "esc", "y", "enter")
        self.assertEqual(await asyncio.wait_for(console.ask_text("Name", TextField("Name"), cancel="Exit"), 2), "y")

    async def test_long_text_scrolls(self):
        console = FakeConsole("pagedown", "down", "2", lines=20)
        rows = [[(f"row {number}", "")] for number in range(50)]
        self.assertEqual(await asyncio.wait_for(console.read("Log", lambda width: rows, keys={"2": "next"}), 2), "next")
        shown = "".join(console._last_lines)
        self.assertIn("13–23 of 50", shown)
        self.assertNotIn("row 11", shown)
        self.assertIsNone(await asyncio.wait_for(FakeConsole("esc").read("Log", lambda width: rows), 2))

    @unittest.skipUnless(os.name == "nt", "Windows console records")
    async def test_pasted_letters_missing_from_the_keyboard_layout_are_read(self):
        def key(down, code, char):
            record = _Record(type=1)
            record.event.key = _Key(down=down, repeat=1, code=code, char=char)
            return record
        # With a Russian layout, Windows types a pasted "a" as Alt and its number on the keypad.
        records = [key(1, 0x12, "\0"), key(1, 0x69, "\0"), key(0, 0x69, "\0"), key(0, 0x12, "a"), key(1, 0x56, "\x16"),
                   key(0, 0x56, "\x16"), key(0, 0x12, "\0")]
        self.assertEqual([name for record in records for name in Terminal()._translate(record)], ["a", "paste"])

    async def test_menu_closes_when_the_item_changes(self):
        changed = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, changed.set)
        self.assertIsNone((await self.choose(until=changed))[0])

    async def test_buttons_light_up_under_the_mouse_and_can_be_clicked(self):
        # The menu starts on row 2: a blank line, the title and another blank line come first.
        answer, console = await self.choose(Mouse("click", 5, 4), Mouse("click", 90, 5), Mouse("move", 6, 5),
                                            Mouse("click", 6, 5))
        self.assertEqual(answer, "c")
        self.assertIn(f"{HOVER}Third", "".join(console.output))
        self.assertNotIn(f"{HOVER}Second", "".join(console.output))

    async def test_typed_digits_always_go_to_the_price(self):
        field = NumberField("Price", 837, 95, presets=[("Lowest", 881), ("Minimum", 95)])
        answer, console = await self.choose("down", "1", "2", "0", "x", "enter", field=field)
        self.assertEqual((answer, field.number), ("a", 120))
        self.assertIn("837", "".join(console.output))

    async def test_up_arrow_leads_to_the_suggested_prices(self):
        presets = [("Average", 900), ("Lowest", 500), ("Minimum", 95)]
        for keys, expected in (
                (["up", "right", "enter", "enter"], ("a", 95)), (["up", "left", "down", "enter"], ("a", 900)),
                (["up", "left", "left", "left", "enter", "enter"], ("a", 900)),  # It stops at the ends.
                (["up", "right", "right", "left", "up", "enter", "down", "enter"], ("c", 500)),
                (["6", "0", "0", "up", "left", "enter", "enter"], ("a", 900)),  # 600 is between 900 and 500.
                (["6", "0", "0", "up", "right", "enter", "enter"], ("a", 500)),
                (["backspace"] * 3 + ["up", "right", "enter", "enter"], ("a", 95)),
                (["up", "right", "7", "0", "0", "enter"], ("a", 700)),  # Typing a price leaves the suggestions.
                (["up", "left", "esc", "enter"], ("a", 500)), (["up", "esc", "left"], ("earlier", 500)),
                (["up", "+", "left", "enter", "enter"], ("a", 900)),
                (["down", "up", "left"], ("earlier", 500)), (["up", "down", "right"], ("next", 500)),
                (["up", Mouse("click", 4, 1)], ("earlier", 500)), (["up", Mouse("click", 4, 8)], ("c", 500))):
            with self.subTest(keys=keys):
                field = NumberField("Price", 500, 95, presets=presets)
                answer, console = await self.choose(*keys, field=field, keys={"left": "earlier", "right": "next"})
                self.assertEqual((answer, field.number), expected)

    async def test_chosen_price_is_marked_in_place_of_the_option(self):
        shown = []
        console = FakeConsole()

        def look():
            console.draw()
            shown.append("".join(console._last_lines))
        field = NumberField("Price", 500, 95, presets=[("Lowest", 500), ("Minimum", 95)])
        console.terminal.events[:] = [look, "up", look, "right", look, "enter", look, "enter"]
        await asyncio.wait_for(console.choose("Pick", OPTIONS, field=field), 2)
        marked = [[name for name in ("Lowest 500", "Minimum 95") if f"{HOVER} {name}" in screen] for screen in shown]
        self.assertEqual(marked, [[], ["Lowest 500"], ["Minimum 95"], []])
        self.assertEqual([f"{BOLD}First" in screen for screen in shown], [True, False, False, True])
        self.assertEqual(["↑ suggested prices" in screen for screen in shown], [True, False, False, True])
        self.assertEqual(["←→ choose a price" in screen for screen in shown], [False, True, True, False])

    async def test_held_enter_does_not_sell_right_after_choosing_a_price(self):
        console = FakeConsole()
        field = NumberField("Price", 500, 95, presets=[("Lowest", 500), ("Minimum", 95)])
        with patch("core.console.live.SETTLE_SECONDS", 0.2):
            task = asyncio.create_task(console.choose("Pick", OPTIONS, field=field))
            await asyncio.sleep(0.3)
            console.terminal.events[:] = ["up", "right", "enter", "enter", "enter"]
            await asyncio.sleep(0.15)
            self.assertEqual((task.done(), field.picking, console.terminal.events), (False, False, []))
            await asyncio.sleep(0.3)
            console.terminal.events[:] = ["enter"]
            self.assertEqual(await asyncio.wait_for(task, 2), "a")

    async def test_price_that_becomes_fixed_gives_the_arrows_back_to_the_menu(self):
        fields = [NumberField("Price", 500, 95, presets=[("Lowest", 500), ("Minimum", 95)])]
        console = FakeConsole()

        def fix():
            fields.clear()
            console.draw()
        console.terminal.events[:] = ["up", fix, "left"]
        self.assertEqual(await asyncio.wait_for(console.choose(
            "Pick", OPTIONS, field=lambda: fields[0] if fields else None, keys={"left": "earlier"}), 2), "earlier")
        for field in (NumberField("How many", 5, 1), TextField("Name")):  # There is nothing to choose from.
            self.assertEqual((await self.choose("up", "down", "enter", field=field))[0], "c")
            self.assertFalse(field.picking)

    def test_number_field_editing(self):
        source = [837]
        field = NumberField("Price", lambda: source[0], 95, 2000, presets=[("Lowest", 881), ("Minimum", 95)])
        for keys, expected in ((["+"], 838), (["esc", "-"], 836), (["esc", "backspace"], 83), (["esc", "1", "backspace"], None),
                               (["esc", "pageup"], 847), (["esc", "tab"], 881), (["tab"], 95), (["-"], 95),
                               (["9", "9", "9", "9", "+"], 2000)):
            with self.subTest(keys=keys):
                self.assertTrue(all(field.handle(key) for key in keys))
                self.assertEqual(field.number, expected)
        field.handle("esc")
        source[0] = 700
        self.assertEqual((field.number, field.problem), (700, ""))
        self.assertFalse(field.handle("esc") or field.handle("left") or field.handle("p"))
        field.handle("9")
        self.assertEqual(field.problem, "minimum is 95")

    async def test_option_that_takes_another_place_needs_a_new_key_press(self):
        shown = [Option("cancel", "Cancel listing")]

        def replace():
            shown[:] = [Option("sell", "Try again")]
        console = FakeConsole()
        with patch("core.console.live.SETTLE_SECONDS", 0.2):
            task = asyncio.create_task(console.choose("Pick", lambda: list(shown)))
            await asyncio.sleep(0.3)  # The protection of a new menu is over.
            replace()
            console.draw()
            console.terminal.events[:] = ["enter"]
            await asyncio.sleep(0.1)
            self.assertFalse(task.done())
            await asyncio.sleep(0.3)
            console.terminal.events[:] = ["enter"]
            self.assertEqual(await asyncio.wait_for(task, 2), "sell")

    async def test_long_menus_scroll_and_switches_keep_the_menu_open(self):
        picked = []
        options = [Option(partial(picked.append, number), f"Row {number}") for number in range(60)]
        options.append(Option("done", "Done"))
        answer, console = await self.choose("down", "enter", *["down"] * 70, "enter", options=options)
        self.assertEqual((answer, picked), ("done", [1]))
        self.assertIn("more", "".join(console.output))

    async def test_number_question(self):
        console = FakeConsole("5", "enter", "1", "2", "0", "enter")
        number = await asyncio.wait_for(console.ask_number("Price", NumberField("Price", None, 100)), 2)
        self.assertEqual(number, 5120)
        self.assertIn("minimum is 100", "".join(console.output))
        self.assertIsNone(await asyncio.wait_for(
            FakeConsole("esc").ask_number("Price", NumberField("Price", 5, 1)), 2))

    def test_unix_input_is_understood(self):
        self.assertEqual(list(parse_input("\x1b[A7\x1b[<35;10;5M\x1b[<0;3;4M\x1b[<0;3;4m\x1b[<64;1;1M\x1b")), [
            "up", "7", Mouse("move", 9, 4), Mouse("click", 2, 3), Mouse("move", 2, 3), Mouse("wheelup", 0, 0), "esc"])

    async def test_screen_is_rewritten_only_when_it_changes(self):
        console = FakeConsole()
        console.draw()
        console.draw()
        self.assertEqual(len(console.output), 1)
        console.add_event("INFO", "news")
        console.draw()
        self.assertEqual(len(console.output), 2)
        self.assertNotIn("\x1b[2J", console.output[1])

    async def test_only_changed_lines_are_written_and_removed_ones_are_erased(self):
        console = FakeConsole()
        shown = ["one", "two", "three"]
        console._screens[None] = (lambda size: [[(text, "")] for text in shown]), True
        console.draw()
        shown[1] = "new"
        console.draw()
        self.assertEqual(console.output[-1], "\x1b[?2026h\x1b[2;1Hnew\x1b[K\x1b[?2026l")
        shown.pop()
        console.draw()
        self.assertIn("\x1b[4;1H\x1b[J", console.output[-1])
        self.assertNotIn("one", console.output[-1])

    async def test_small_window_keeps_the_menu(self):
        console = FakeConsole(columns=30, lines=8)
        console._screens[None] = (lambda size: [[(f"card {number}", "")] for number in range(20)]), True
        console._bodies[None] = lambda: [[("menu", "")]]
        console.draw()
        self.assertIn("\x1b[8;1H", console.output[-1])
        self.assertNotIn("\x1b[9;1H", console.output[-1])
        self.assertIn("menu", console.output[-1])

    async def test_session_restores_the_terminal_and_keeps_the_history(self):
        console = FakeConsole()
        printed = io.StringIO()
        with redirect_stdout(printed), self.assertRaises(ValueError):
            with console.session(lambda size: []):
                Display.error("Listing failed")
                logging.getLogger("x").warning("Slow down")
                self.assertEqual(printed.getvalue(), "")
                raise ValueError
        self.assertIn("Listing failed", printed.getvalue())
        self.assertIn("Slow down", printed.getvalue())
        self.assertTrue(console.output[-1].endswith("\x1b[?1049l"))
        self.assertIsNone(Display.sink)
        console.terminal.stop.assert_called_once()

    def test_fit_counts_wide_characters_and_drops_control_codes(self):
        self.assertEqual(fit([("ab\x1b[2Jcd", ""), ("ef", "")], 7), "ab[2Jcd"[:7])
        self.assertEqual(fit([("日本語", "")], 5), "日本")

    async def run_until_exit(self, *events, work=None):
        """Run a session that only the user can end. Return its console and whether the work was cancelled."""
        console, cancelled = FakeConsole(*events), []

        async def wait():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        async def session():
            with console.session(lambda size: []):
                await (work(console) if work else wait())
        with redirect_stdout(io.StringIO()):
            try:
                await asyncio.wait_for(session(), 2)
            finally:
                self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        return console, cancelled

    async def test_ctrl_c_asks_before_leaving(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

        async def menu(console):
            self.assertEqual(await console.choose("Pick", OPTIONS), "a")
            self.assertIn("Exit AutoSeller?", "".join(console.output))

        # "No" comes first, and keys pressed in the question do not reach the menu below it.
        await self.run_until_exit("interrupt", "enter", "enter", work=menu)
        await self.run_until_exit("interrupt", "esc", "enter", work=menu)
        for keys in (("interrupt", "down", "enter"), ("interrupt", "interrupt")):
            with self.subTest(keys=keys), self.assertRaises(ConsoleExit):
                await self.run_until_exit(*keys, work=menu)

    async def test_ctrl_c_signal_while_busy(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

        async def work(console):
            with console.busy("Listing"):
                signal.raise_signal(signal.SIGINT)
                await asyncio.sleep(0.15)
                self.assertIn("Exit AutoSeller?", "".join(console.output))
                signal.raise_signal(signal.SIGINT)
                await asyncio.sleep(5)
        with self.assertRaises(ConsoleExit):
            await self.run_until_exit(work=work)
