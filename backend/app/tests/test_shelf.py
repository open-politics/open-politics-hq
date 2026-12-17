"""The shelf — `core/shelf.py`: texts in parts, read while they are written."""
from __future__ import annotations

import os

import pytest

from app.core.shelf import Shelf


@pytest.fixture
def shelf(tmp_path, monkeypatch) -> Shelf:
    shelf = Shelf("test", keep=3)
    monkeypatch.setattr(shelf, "_dir", tmp_path)
    return shelf


def test_an_entry_is_read_as_far_as_it_goes(shelf):
    reader = shelf.open("k")                        # before there is one
    assert reader.next() is None and not reader.ended
    with shelf.write("k") as add:
        add("one")
        assert reader.next() == "one"
        assert reader.next() is None and not reader.ended
        add("twö")
        assert not shelf.holds("k")
        assert shelf.open("k").next() == "one"      # joining late starts at the first
        assert reader.next() == "twö"
    assert shelf.holds("k")
    assert reader.next() is None and reader.ended


def test_a_part_is_read_once_all_of_it_is_there(shelf, tmp_path):
    with shelf.write("k") as add:
        add("a longer part than its first few bytes")
    (path,) = tmp_path.iterdir()
    written = path.read_bytes()
    reader = shelf.open("k")
    for size in (2, 7, len(written) - 5):
        path.write_bytes(written[:size])
        assert reader.next() is None and not reader.ended
    path.write_bytes(written)
    assert reader.next() == "a longer part than its first few bytes"


def test_an_entry_whose_writer_died_is_written_anew(shelf):
    with pytest.raises(RuntimeError), shelf.write("k") as add:
        add("old one")
        add("old two")
        raise RuntimeError
    assert not shelf.holds("k")
    reader = shelf.open("k")
    assert reader.next() == "old one"
    with shelf.write("k") as add:
        add("new one")
    # Who was reading the old one begins again with the new.
    assert [reader.next(), reader.next(), reader.ended] == ["new one", None, True]


def test_the_least_lately_read_goes_first(shelf, tmp_path):
    for k, name in enumerate("abc"):
        with shelf.write(name) as add:
            add(name)
        os.utime(shelf._path(name), (k, k))
    shelf.open("a").next()
    with shelf.write("d") as add:
        add("d")
    assert [shelf.holds(name) for name in "abcd"] == [True, False, True, True]
