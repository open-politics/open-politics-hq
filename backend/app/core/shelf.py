"""Shelf — texts in parts, readable by every worker on this host while they are
being written.

One worker writes an entry, part by part; any number read it from its start, as
far as it goes, and find the rest as it comes. Written out, it stays for whoever
asks later. The key holds everything that determines the text, a run's watermark
among it, so an entry can be dropped but never be stale.

On local disk and not in Redis: a big run's graph is tens of MB, and Redis here
is small and evicts.

    an entry    one file: each part gzipped, behind its length; a length of 0
                ends it. Without that end it is still being written — or its
                writer died, and the next one writes it anew.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import tempfile
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

_LENGTH = 4
_END = bytes(_LENGTH)


class Shelf:
    def __init__(self, name: str, keep: int) -> None:
        self._dir = Path(tempfile.gettempdir()) / "hq-shelf" / name
        self._keep = keep

    def _path(self, key: Hashable) -> Path:
        return self._dir / hashlib.sha1(repr(key).encode()).hexdigest()

    @contextmanager
    def write(self, key: Hashable) -> Iterator[Callable[[str], None]]:
        """Write the entry: call what this yields with each part, none of them
        empty. It ends with the block; a block that fails leaves it open."""
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._path(key)
        # A new file, not the old one emptied: who is reading that keeps it, and
        # sees that the name means another now.
        path.unlink(missing_ok=True)
        with open(path, "xb") as file:
            self._tidy()

            def add(part: str) -> None:
                data = gzip.compress(part.encode(), compresslevel=1)
                file.write(len(data).to_bytes(_LENGTH) + data)
                file.flush()

            yield add
            file.write(_END)

    def holds(self, key: Hashable) -> bool:
        """Whether the entry is there, to its end. (A part's own last bytes are
        the length of its text, so they are never an end.)"""
        try:
            with open(self._path(key), "rb") as file:
                file.seek(-_LENGTH, os.SEEK_END)
                return file.read() == _END
        except OSError:
            return False

    def open(self, key: Hashable) -> Reader:
        """The entry from its start, also before there is one."""
        return Reader(self._path(key))

    def _tidy(self) -> None:
        def used(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except FileNotFoundError:
                return 0.0

        for old in sorted(self._dir.iterdir(), key=used, reverse=True)[self._keep:]:
            old.unlink(missing_ok=True)


class Reader:
    """One reader's place in an entry. An entry written anew meanwhile is read
    again from the start."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file: BinaryIO | None = None
        self.ended = False

    def next(self) -> str | None:
        """The next part; None when there is none yet — or, ``ended``, none to
        come."""
        self._follow()
        if self._file is None or self.ended:
            return None
        at = self._file.tell()
        head = self._file.read(_LENGTH)
        if head == _END:
            self.ended = True
            return None
        length = int.from_bytes(head)
        data = self._file.read(length)
        if len(head) < _LENGTH or len(data) < length:
            self._file.seek(at)             # not all of it is written
            return None
        return gzip.decompress(data).decode()

    def _follow(self) -> None:
        """Have the file open that the name means now."""
        try:
            now = os.stat(self._path)
            if self._file is None or os.fstat(self._file.fileno()).st_ino != now.st_ino:
                file = open(self._path, "rb", buffering=0)
                self.close()
                self._file, self.ended = file, False
                os.utime(self._path)        # read lately, so kept longer
        except FileNotFoundError:
            pass                            # not yet, or no longer: what is open stays

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
