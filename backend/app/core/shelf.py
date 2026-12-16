"""Shelf — finished texts every worker on this host can read.

`Recent` keeps a process's last readings; a shelf keeps them where the other
uvicorn workers find them too. Same contract: the key holds everything that
determines the text, a run's watermark among it, so an entry can be dropped
but never be stale.

On local disk and not in Redis: a big run's graph is tens of MB, and Redis
here is small and evicts. Best effort: whatever goes wrong reads as a miss.
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import tempfile
from collections.abc import Hashable
from pathlib import Path

logger = logging.getLogger(__name__)


class Shelf:
    def __init__(self, name: str, keep: int) -> None:
        self._dir = Path(tempfile.gettempdir()) / "hq-shelf" / name
        self._keep = keep

    def _path(self, key: Hashable) -> Path:
        return self._dir / f"{hashlib.sha1(repr(key).encode()).hexdigest()}.gz"

    def get(self, key: Hashable) -> str | None:
        path = self._path(key)
        try:
            text = gzip.decompress(path.read_bytes()).decode()
            os.utime(path)
            return text
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001 — a shelf that fails is a miss
            logger.warning("shelf: could not read %s", path, exc_info=True)
            return None

    def put(self, key: Hashable, text: str) -> None:
        path = self._path(key)
        part = path.with_name(f"{path.name}.{os.getpid()}.part")
        try:
            self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            part.write_bytes(gzip.compress(text.encode(), compresslevel=1))
            os.replace(part, path)
            kept = sorted(self._dir.glob("*.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in kept[self._keep:]:
                old.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            logger.warning("shelf: could not keep %s", path, exc_info=True)
            part.unlink(missing_ok=True)
