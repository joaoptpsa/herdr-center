"""Minimal silent blank spacer pane process for herdr-center."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import termios
import tty
from types import FrameType
from typing import Any

ESC = "\x1b"
ENTER_BLANK_SCREEN = f"{ESC}[?1049h{ESC}[2J{ESC}[H{ESC}[?25l"
EXIT_BLANK_SCREEN = f"{ESC}[?25h{ESC}[?1049l"


def _handle_terminate(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def run_spacer() -> int:
    """Display a blank cursorless screen, discard input, and exit cleanly on EOF/SIGTERM."""
    signal.signal(signal.SIGTERM, _handle_terminate)
    signal.signal(signal.SIGINT, _handle_terminate)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _handle_terminate)

    fd = sys.stdin.fileno()
    saved_termios: list[Any] | None = None
    if sys.stdin.isatty():
        try:
            saved_termios = termios.tcgetattr(fd)
            tty.setraw(fd)
        except (OSError, termios.error):
            saved_termios = None

    try:
        sys.stdout.write(ENTER_BLANK_SCREEN)
        sys.stdout.flush()
        while True:
            try:
                chunk = os.read(fd, 1024)
            except OSError:
                break
            if not chunk:
                break
    finally:
        if saved_termios is not None:
            with contextlib.suppress(OSError, termios.error):
                termios.tcsetattr(fd, termios.TCSADRAIN, saved_termios)
        with contextlib.suppress(OSError):
            sys.stdout.write(EXIT_BLANK_SCREEN)
            sys.stdout.flush()
    return 0


def main() -> int:
    """Entrypoint for the spacer pane."""
    try:
        return run_spacer()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0
