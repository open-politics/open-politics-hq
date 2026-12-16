"""The cycle collector, kept out of big builds.

A graph build only grows its heap, and every full collection walks all of it:
on run 433 that was a third of the build (17.6 of 56 s of CPU, down to 1.9).
Young collections go on; full ones wait until the last build is done.
"""
from __future__ import annotations

import gc
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_lock = threading.Lock()
_holders = 0
_usual: tuple[int, int, int] | None = None


@contextmanager
def held() -> Iterator[None]:
    """No full collections while the block runs. Process-wide, and shared:
    overlapping builds hold it together, the last one out gives it back."""
    global _holders, _usual
    with _lock:
        if _holders == 0:
            _usual = gc.get_threshold()
            gc.set_threshold(_usual[0], _usual[1], 1_000_000_000)
        _holders += 1
    try:
        yield
    finally:
        with _lock:
            _holders -= 1
            if _holders == 0 and _usual is not None:
                gc.set_threshold(*_usual)
