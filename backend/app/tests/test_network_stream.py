"""The network stream — `routes/network.py`, through the app.

Real Postgres, real app. The route reads on sessions of its own, so the runs
are committed here and go with their infospace. Pins that a graph comes in
parts, as it is read:

* newest annotations first, each part saying how much of the run is in —
  against the total the frame gave;
* reopened, joined late or asked for by another worker, it is the same parts
  from the first, written once;
* a stream that leaves does not stop the writing, and a writer that dies
  leaves nothing that looks finished;
* where only the whole graph can say what a query shows, it comes whole, each
  time twice as much is in.
"""
from __future__ import annotations

import asyncio
import gc
import json
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import fastapi.routing
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from app.api.routes import network as route
from app.core import collector
from app.core.config import settings
from app.core.db import engine, reason
from app.tests.test_graph_stream import _annotation, _asset, _run, _schema_with
from app.tests.test_network import CONTRACT, added, doc

API = settings.API_V1_STR
#: More than the first two windows hold: 50, then 100.
ARTICLES = 160


@pytest.fixture(scope="module")
def written(infospace_factory, user_id):
    """A committed run of so many articles, and a way to add one to it."""
    def make(articles: int):
        iid = infospace_factory(f"Network Stream {uuid.uuid4().hex[:6]}", user_id)
        with Session(engine) as db:
            sid, run_id = _schema_with(db, iid, user_id, CONTRACT), _run(db, iid, user_id, "r")
            db.execute(text("INSERT INTO runschemalink (run_id, schema_id) VALUES (:r, :s)"),
                       {"r": run_id, "s": sid})
            db.commit()

        def add(*numbers: int) -> None:
            with Session(engine) as db:
                for i in numbers:
                    _annotation(db, iid, user_id, run_id, sid, _asset(db, iid, user_id, f"A{i}"),
                                doc([f"Ann {i % 7}", f"Bob {i}"], [f"Rome {i % 5}"]))
                db.commit()

        add(*range(articles))
        return (iid, run_id), add
    return make


@pytest.fixture(scope="module")
def run(written) -> tuple[int, int]:
    return written(ARTICLES)[0]


@pytest.fixture(autouse=True)
def _shelf(tmp_path, monkeypatch):
    """Nothing at hand from another test, or from another run of them."""
    monkeypatch.setattr(route._SHELF, "_dir", tmp_path)


def _stream(client, headers, iid: int, run_id: int, **body) -> list[tuple[str, str]]:
    """One whole stream: its events in order, the data as text, untouched."""
    events = []
    with client.stream(
        "POST", f"{API}/infospaces/{iid}/runs/{run_id}/network",
        headers=headers, json={"follow": False, **body},
    ) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                events.append((kind, line[6:]))
    return events


def _read(events: list[tuple[str, str]]) -> list[tuple[str, int]]:
    """What came between the frame and ``ready``, and how much was in by then."""
    return [(kind, json.loads(data)["meta"]["read"]) for kind, data in events[1:-1]]


def test_a_graph_comes_in_parts_newest_first(client, headers, run):
    events = _stream(client, headers, *run)
    assert [kind for kind, _ in events] == ["frame", *["part"] * 4, "ready"]
    frame, *parts, ready = (json.loads(data) for _, data in events)

    assert _read(events) == [("part", 50), ("part", 150), ("part", 160), ("part", 160)]
    assert frame["totals"]["annotations"] == ARTICLES       # what a bar runs up to
    assert ready["cached"] is False

    assert [p["first"] for p in parts] == [True, False, False, False]
    assert "Bob 159" in parts[0]["nodes"]["name"] and "Bob 0" not in parts[0]["nodes"]["name"]
    names = {n["name"] for n in added(parts).nodes}
    assert {f"Bob {i}" for i in range(ARTICLES)} <= names
    # All of the Anns were in the first part: from then on they only change.
    ann = [n for n in added(parts).nodes if n["name"].startswith("Ann")]
    assert len(ann) == 7 and sum(len(n["ann"]) for n in ann) == ARTICLES


def test_reopened_it_is_the_same_parts(client, headers, run):
    first, again = _stream(client, headers, *run), _stream(client, headers, *run)
    assert json.loads(again[-1][1])["cached"] is True
    assert again[1:-1] == first[1:-1]


def test_what_only_the_whole_can_say_comes_whole(client, headers, run):
    events = _stream(client, headers, *run, q="degree>0")
    assert _read(events) == [("part", 50), ("part", 150), ("building", 160), ("part", 160)]
    parts = [json.loads(data) for kind, data in events if kind == "part"]
    assert all(p["first"] for p in parts)
    sizes = [len(p["nodes"]["id"]) for p in parts]
    assert 0 < sizes[0] < sizes[1] < sizes[2]


def test_a_node_cap_stops_the_reading_and_says_so(client, headers, run):
    events = _stream(client, headers, *run, max_nodes=40)
    assert _read(events) == [("part", 50), ("building", 50)]
    part = json.loads(events[1][1])
    assert part["meta"]["capped"] is True and len(part["nodes"]["id"]) == 40


def test_a_run_of_nothing_is_a_graph_of_nothing(client, headers, written):
    run, _ = written(0)
    for q in (None, "degree>0"):
        kind, data = _stream(client, headers, *run, q=q)[1]
        assert kind == "part"
        assert json.loads(data)["first"] is True and json.loads(data)["nodes"]["id"] == []


def test_a_live_run_comes_again_after_each_burst(client, headers, written, monkeypatch):
    run, add = written(3)

    async def changes(*_, **__):
        await asyncio.to_thread(add, 3)
        yield False
        yield False                                 # a burst that changed no row

    monkeypatch.setattr(route.live, "changes", changes)
    events = _stream(client, headers, *run, follow=True)
    assert [kind for kind, _ in events] == [
        "frame", "part", "part", "ready", "frame", "part", "part", "ready", "deadline"]
    before, after = json.loads(events[1][1]), json.loads(events[5][1])
    assert before["first"] and after["first"]
    assert "Bob 3" not in before["nodes"]["name"] and "Bob 3" in after["nodes"]["name"]


def test_a_quiet_stream_is_kept_alive(client, headers, run, monkeypatch):
    """A proxy gives up on a connection that says nothing; windows take seconds."""
    assert fastapi.routing._PING_INTERVAL == 3.0                # what `main.py` sets
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)

    def write(self, add):
        time.sleep(0.4)
        add('part {"late": true}')

    monkeypatch.setattr(route._Run, "write", write)
    with client.stream("POST", f"{API}/infospaces/{run[0]}/runs/{run[1]}/network",
                       headers=headers, json={"follow": False}) as response:
        lines = list(response.iter_lines())
    quiet = lines[lines.index("event: frame"):lines.index("event: part")]
    assert quiet.count(": ping") >= 2


async def _all(key: tuple, run) -> list[str]:
    return [data async for _, data in route._graph(key, run)]


def test_the_writing_outlives_the_stream_that_asked():
    writes = []

    def write(add):
        writes.append(1)
        for k in range(4):
            add(f"part {k}")
            time.sleep(0.1)

    async def scenario():
        run, key = types.SimpleNamespace(write=write), ("outlives", uuid.uuid4().hex)
        listener = asyncio.ensure_future(_all(key, run))
        await asyncio.sleep(0.15)
        listener.cancel()                           # the client is gone
        # The next one comes in the middle, and has all of it.
        assert await _all(key, run) == ["0", "1", "2", "3"]

    asyncio.run(scenario())
    assert writes == [1]


def test_workers_write_a_graph_once_between_them():
    writes = []

    def write(add):
        writes.append(1)
        add("part 0")
        time.sleep(0.5)
        add("part 1")

    run, key = types.SimpleNamespace(write=write), ("once", uuid.uuid4().hex)

    # `_written` is what each process runs: nothing of `_BUILDS` in it.
    def worker(_):
        while not route._written(key, run):
            time.sleep(0.05)
        with closing(route._SHELF.open(key)) as reader:
            return [reader.next(), reader.next(), reader.next(), reader.ended]

    with ThreadPoolExecutor(3) as workers:
        assert list(workers.map(worker, range(3))) == [["part 0", "part 1", None, True]] * 3
    assert writes == [1]


def test_a_writer_that_dies_is_heard_and_started_over():
    writes = []

    def write(add):
        writes.append(1)
        add("part 0")
        if len(writes) == 1:
            raise RuntimeError("no space left")
        add("part 1")

    async def scenario():
        run, key = types.SimpleNamespace(write=write), ("dies", uuid.uuid4().hex)
        with pytest.raises(RuntimeError, match="no space left"):
            await _all(key, run)
        assert not route._SHELF.holds(key)
        # What was left of it, then all of the new one, from its first.
        assert await _all(key, run) == ["0", "0", "1"]

    asyncio.run(scenario())
    assert len(writes) == 2


def test_the_collector_is_given_back_by_the_last_to_leave():
    usual = gc.get_threshold()
    with collector.held():
        with collector.held():
            pass
        assert gc.get_threshold()[2] > 1_000_000
    assert gc.get_threshold() == usual


def test_an_error_names_its_reason_and_keeps_the_statement_to_itself():
    lost = OperationalError("SELECT value FROM annotation", {"ids": [1, 2]}, Exception(
        "server closed the connection unexpectedly\n\tThis probably means the server terminated abnormally"))
    assert reason(lost) == "server closed the connection unexpectedly"
    assert reason(ValueError("no such field")) == "no such field"
    assert reason(MemoryError()) == "MemoryError"
