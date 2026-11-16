"""Console + file logging for the port engine.

Every command opens one log file under ``logs/`` so a build can be audited
later without re-reading the console scrollback. The location follows
``PORTENGINE_LOGS``; when it is not writable (for example a checkout owned by
another user), logging degrades to the console instead of failing the command.
"""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

from .paths import LOGS

_PREFIX = {
    "step": "==",
    "info": "  ",
    "ok": "ok",
    "warn": "!!",
    "fail": "XX",
}


class _Log:
    def __init__(self) -> None:
        self._file = None
        self.path: Path | None = None

    def open(self, name: str) -> Path | None:
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            LOGS.mkdir(parents=True, exist_ok=True)
            self.path = LOGS / f"{stamp}-{name}.log"
            self._file = self.path.open("w", encoding="utf-8")
        except OSError:
            self.path = None
            self._file = None
            print(f"[!!] {LOGS} is not writable; logging to the console only",
                  flush=True)
        return self.path

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def write(self, level: str, message: str) -> None:
        prefix = _PREFIX.get(level, "  ")
        text = f"[{prefix}] {message}"
        print(text, flush=True)
        if self._file is not None:
            self._file.write(text + "\n")
            self._file.flush()


_log = _Log()


def open_log(name: str) -> Path:
    return _log.open(name)


def close_log() -> None:
    _log.close()


def step(message: str) -> None:
    _log.write("step", message)


def info(message: str) -> None:
    _log.write("info", message)


def ok(message: str) -> None:
    _log.write("ok", message)


def warn(message: str) -> None:
    _log.write("warn", message)


def fail(message: str) -> None:
    _log.write("fail", message)


def rule(width: int = 74) -> None:
    _log.write("info", "-" * width)


def stream() -> "sys.TextIO":
    """Return the underlying stream, used for subprocess passthrough."""
    return sys.stdout


def block(text: str) -> None:
    """Print a multi-line block verbatim and mirror it into the log file."""
    print(text, flush=True)
    if _log._file is not None:
        _log._file.write(text + "\n")
        _log._file.flush()
