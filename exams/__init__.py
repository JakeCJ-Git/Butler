"""Exams against the real model. Only one runs at a time on this computer: the family's live butler shares the card."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import IO

_held: IO[str] | None = None  # the system lets go of the lock when the process ends, however it ends


# Which model server the exams use, if no address is given: set both to run them on another machine.
URL = os.environ.get("BUTLER_EXAM_URL", "http://127.0.0.1:11435")
MODEL = os.environ.get("BUTLER_EXAM_MODEL", "butler-text:4b")


def take_the_seat() -> None:
    """Wait until no other exam is running, in any working folder."""
    global _held
    if _held is not None:
        return
    seat = open(Path(tempfile.gettempdir()) / "butler-exam.lock", "a+", encoding="utf-8")
    started = time.monotonic()
    while True:
        try:
            seat.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(seat.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(seat, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            time.sleep(1)
    _held = seat
    if (waited := time.monotonic() - started) > 1:
        print(f"(waited {waited:.0f}s for another exam to finish)", flush=True)


if any(arg.startswith("exams.") for arg in sys.orig_argv):  # python -m exams.<name>, not a test that borrows from here
    take_the_seat()
