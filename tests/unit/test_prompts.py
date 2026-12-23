"""``mizzle init`` in a real (pseudo) terminal."""

import os
import signal
import sys
import time
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("needs a pseudo terminal", allow_module_level=True)

import pty
import select

DOWN, UP = b"\x1b[B", b"\x1b[A"


def run(folder: Path, *steps: tuple[str, bytes], **env: str) -> tuple[int, str]:
    """Wait for each text, then press the keys after it. The exit code and the output."""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(folder)
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # a background job ignores it
        code = "from mizzle.kit.cli import main; raise SystemExit(main(['init']))"
        os.execve(
            sys.executable,
            [sys.executable, "-c", code],
            {"COLUMNS": "80", "TERM": "xterm", "PYTHONIOENCODING": "utf-8", **os.environ, **env},
        )
    seen, left, end = "", list(steps), time.monotonic() + 20
    start = 0
    while time.monotonic() < end:
        if left and left[0][0] in seen[start:]:
            start = len(seen)
            os.write(fd, left.pop(0)[1])
        if select.select([fd], [], [], 0.05)[0]:
            try:
                data = os.read(fd, 4096)
            except OSError:  # Linux: the other side has ended
                break
            if not data:
                break
            seen += data.decode()
    os.close(fd)
    _, status = os.waitpid(pid, 0)
    assert not left, seen
    return os.waitstatus_to_exitcode(status), seen


def test_arrow_keys(tmp_path: Path) -> None:
    code, seen = run(
        tmp_path,
        ("Enter", DOWN),
        ("Enter", DOWN),
        ("Enter", DOWN),  # past the end: the first one
        ("Enter", UP),
        ("Enter", b"\r"),
        ("write tables", b"\r"),
        ("Schema file", b"bad-name.py\n"),
        ("▲", b"app/schema.py\n"),
        ("Migrations folder", b"\n"),
        ("database URL", b"\n"),
    )
    assert code == 0, seen
    config = (tmp_path / "mizzle.toml").read_text()
    assert 'dialect = "mysql"' in config and 'schema = "app.schema"' in config
    assert "✓" in seen and "\x1b[36m" in seen
    assert seen.count("\x1b[?25l") == seen.count("\x1b[?25h") == 2  # the cursor is back


@pytest.mark.parametrize("key", [b"\x03", b"\x04"])
def test_stop(tmp_path: Path, key: bytes) -> None:
    code, seen = run(tmp_path, ("Enter", key))
    assert code == 130 and "\x1b[?25h" in seen and "Traceback" not in seen
    assert list(tmp_path.iterdir()) == []


def test_plain_terminals(tmp_path: Path) -> None:
    names = (
        ("write tables", b"1\n"),
        ("Schema", b"\n"),
        ("Migrations", b"\n"),
        ("database URL", b"\n"),
    )
    for folder, first, env in (
        ("dumb", ("Choose", b"2\n"), {"TERM": "dumb"}),
        ("ascii", ("Enter", DOWN + b"\n"), {"PYTHONIOENCODING": "ascii"}),
        ("no_color", ("Enter", b"2\n"), {"NO_COLOR": "1"}),
    ):
        (tmp_path / folder).mkdir()
        code, seen = run(tmp_path / folder, first, *names, **env)
        assert code == 0, seen
        assert 'dialect = "sqlite"' in (tmp_path / folder / "mizzle.toml").read_text()
        assert ("\x1b" in seen) == (folder != "dumb")
        assert ("\x1b[36m" in seen) == (folder == "ascii")
