"""Questions in the terminal: a list with the arrow keys, and a line of text.

Where a key cannot be read alone (``TERM=dumb``, an old console) the list is numbered and the
answer is typed. ``NO_COLOR`` turns the colors off."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from shutil import get_terminal_size
from typing import NoReturn

_CYAN, _GREEN, _YELLOW, _DIM, _BOLD = "36", "32", "33", "2", "1"
_ASCII = str.maketrans("◆◇│┌└●○✓▲", "*o|++>-+!")


def stop() -> NoReturn:
    """Ctrl-D ends the command as Ctrl-C does."""
    raise KeyboardInterrupt


def _fancy() -> bool:
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("TERM") != "dumb"
        and get_terminal_size().columns >= 60  # a line that wraps cannot be drawn again
    )


def _style(text: str, code: str) -> str:
    if os.environ.get("NO_COLOR") or not _fancy():
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _show(text: str, end: str = "\n") -> None:
    try:
        text.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        text = text.translate(_ASCII)
    print(text, end=end, flush=True)


def _bar(text: str = "") -> None:
    _show(f"{_style('│', _DIM)}  {text}".rstrip())


if sys.platform == "win32":
    import msvcrt

    @contextmanager
    def _keys() -> Generator[Callable[[], str]]:
        subprocess.run("", shell=True, check=False)  # turns on the escape sequences

        def key() -> str:
            char = msvcrt.getwch()
            if char in "\x00\xe0":
                return {"H": "up", "P": "down"}.get(msvcrt.getwch(), "")
            return char

        yield key

else:
    import select
    import termios
    import tty

    @contextmanager
    def _keys() -> Generator[Callable[[], str]]:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSADRAIN)

        def key() -> str:
            char = os.read(fd, 1)
            if char != b"\x1b":
                return char.decode("ascii", "ignore") if char else "\x04"
            while len(char) < 3 and select.select([fd], [], [], 0.05)[0]:
                char += os.read(fd, 1)
            return {b"A": "up", b"B": "down"}.get(char[2:], "")

        try:
            yield key
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def intro(title: str) -> None:
    _show(f"\n{_style('┌', _DIM)}  {_style(title, _BOLD)}")
    _bar()


def done(lines: Sequence[str]) -> None:
    for line in lines:
        _show(f"{_style('✓', _GREEN)}  {line}")
    _bar()


def outro(title: str, lines: Sequence[str]) -> None:
    _show(f"{_style('└', _DIM)}  {_style(title, _BOLD)}\n")
    for line in lines:
        print(f"   {line}")


def choose(question: str, options: Sequence[tuple[str, str]]) -> int:
    """The index of the chosen ``(name, note)``. The first one is the default."""
    if not _fancy():
        return _choose_by_number(question, options)

    def draw(at: int) -> None:
        _show(f"{_style('◆', _CYAN)}  {_style(question, _BOLD)}")
        for i, (name, note) in enumerate(options):
            mark = _style("●", _CYAN) if i == at else _style("○", _DIM)
            text = name if i == at else _style(name, _DIM)
            _bar(f"{mark} {text}" + (_style(f"  {note}", _DIM) if note else ""))
        _show(_style("└  ↑/↓ and Enter" if _unicode() else "+  arrow keys and Enter", _DIM))

    def erase() -> None:
        _show(f"\x1b[{len(options) + 2}A\x1b[J", end="")

    at = 0
    _show("\x1b[?25l", end="")  # no cursor
    try:
        with _keys() as key:
            draw(at)
            while (pressed := key()) not in ("\r", "\n"):
                if pressed in ("\x03", "\x04"):
                    stop()
                if pressed in ("up", "k"):
                    at = (at - 1) % len(options)
                elif pressed in ("down", "j"):
                    at = (at + 1) % len(options)
                elif pressed.isdigit() and 0 < int(pressed) <= len(options):
                    at = int(pressed) - 1
                else:
                    continue
                erase()
                draw(at)
            erase()
    finally:
        _show("\x1b[?25h", end="")
    _show(f"{_style('◇', _GREEN)}  {question}")
    _bar(_style(options[at][0], _DIM))
    _bar()
    return at


def _unicode() -> bool:
    try:
        "↑↓".encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _choose_by_number(question: str, options: Sequence[tuple[str, str]]) -> int:
    print(question)
    for i, (name, note) in enumerate(options, 1):
        print(f"  {i}. {name}" + (f" ({note})" if note else ""))
    names = [name.lower() for name, _ in options]
    while True:
        answer = _line("Choose [1]: ").lower() or "1"
        if answer in names:
            return names.index(answer)
        if answer.isdecimal() and 0 < int(answer) <= len(options):
            return int(answer) - 1
        print(f"  enter a number from 1 to {len(options)}")


def _line(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        print()
        stop()


def ask(question: str, default: str, problem: Callable[[str], str | None]) -> str:
    """A line of text. ``problem`` says what is wrong with an answer, which is asked again."""
    fancy = _fancy()
    if fancy:
        _show(f"{_style('◇', _CYAN)}  {question} {_style(f'(Enter: {default})', _DIM)}")
    while True:
        answer = _line(("│  " if _unicode() else "|  ") if fancy else f"{question} [{default}]: ")
        if fancy and not answer:
            _show("\x1b[1A\x1b[J", end="")
            _bar(_style(default, _DIM))
        answer = answer or default
        if (wrong := problem(answer)) is None:
            if fancy:
                _bar()
            return answer
        if fancy:
            _bar(_style(f"▲ {wrong}", _YELLOW))
        else:
            print(f"  {wrong}")
