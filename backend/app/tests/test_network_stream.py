"""The network stream — `routes/network.py`, through the app.

Real Postgres, real app. The route reads on sessions of its own, so the run is
committed here and goes with its infospace. Pins that a graph is sent as it
was built:

* the ``network`` event carries the packed columns as a JSON object — encoded
  once, with the build, not again as a string on its way out;
* reopening an unchanged run builds nothing and sends the same text;
* a big run sends its newest annotations' graph first, the whole one last;
* a stream that leaves mid-build does not stop the build, and what it built
  is there for the next one;
* workers asked for the same graph build it once between them.
"""
from __future__ import annotations

import asyncio
import gc
import json
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from app.api.routes import network as route
from app.core import collector
from app.core.config import settings
from app.core.db import engine, reason
from app.tests.test_graph_stream import _annotation, _asset, _run, _schema_with
from app.tests.test_network import CONTRACT, doc

API = settings.API_V1_STR


@pytest.fixture(scope="module")
def run(infospace_factory, user_id) -> tuple[int, int]:
    """Three articles under one run, committed."""
    iid = infospace_factory(f"Network Stream {uuid.uuid4().hex[:6]}", user_id)
    with Session(engine) as db:
        sid = _schema_with(db, iid, user_id, CONTRACT)
        run_id = _run(db, iid, user_id, "r")
        for title, value in {
            "A1": doc(["Ann", "Bob"], ["Rome"]),
            "A2": doc(["Ann"], ["Oslo"]),
            "A3": doc(["Cy"], ["Rome", "Oslo"]),
        }.items():
            _annotation(db, iid, user_id, run_id, sid, _asset(db, iid, user_id, title), value)
        db.commit()
    return iid, run_id


@pytest.fixture(autouse=True)
def _shelf(tmp_path, monkeypatch):
    """Nothing at hand from another test, or from another run of them."""
    monkeypatch.setattr(route._SHELF, "_dir", tmp_path)
    route._CACHE._items.clear()


def _stream(client, headers, iid: int, run_id: int, graphs: list[dict] | None = None) -> dict[str, str]:
    """One whole stream as ``{event: data}`` — the data as text, untouched.
    ``graphs`` collects every graph in the order it came."""
    events: dict[str, str] = {}
    with client.stream(
        "POST", f"{API}/infospaces/{iid}/runs/{run_id}/network",
        headers=headers, json={"follow": False},
    ) as response:
        assert response.status_code == 200, response.read()
        kind = None
        for line in response.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                events[kind] = line[6:]
                if kind == "network" and graphs is not None:
                    graphs.append(json.loads(line[6:]))
    return events


def test_a_graph_is_sent_as_it_was_built(client, headers, run):
    first = _stream(client, headers, *run)
    assert [kind for kind in first if kind != "building"] == ["frame", "network", "ready"]
    assert json.loads(first["ready"])["cached"] is False

    graph = json.loads(first["network"])
    assert {"Ann", "Bob", "Cy", "Rome", "Oslo"} <= set(graph["nodes"]["name"])
    assert len(graph["nodes"]["id"]) == len(graph["nodes"]["name"])
    assert graph["meta"]["capped"] is False

    again = _stream(client, headers, *run)
    assert json.loads(again["ready"])["cached"] is True
    assert again["network"] == first["network"]


def test_a_big_run_shows_its_newest_first(client, headers, run, monkeypatch):
    monkeypatch.setattr(route, "LOOKS", (1, 2))
    monkeypatch.setattr(route, "LOOK_SHARE", 1)
    graphs: list[dict] = []
    _stream(client, headers, *run, graphs)
    assert [g["meta"]["newest"] for g in graphs] == [1, 2, None]
    named = [set(g["nodes"]["name"]) for g in graphs]
    assert {"Cy", "Rome", "Oslo"} <= named[0] and "Bob" not in named[0]
    assert named[0] <= named[1] <= named[2] and {"Ann", "Bob"} <= named[2]

    # Reopened, the whole is at hand: no looks, here or on another worker.
    for forget in (lambda: None, route._CACHE._items.clear):
        forget()
        graphs.clear()
        _stream(client, headers, *run, graphs)
        assert [g["meta"]["newest"] for g in graphs] == [None]


def test_a_build_outlives_the_stream_that_asked():
    builds = []

    def network(newest):
        builds.append(newest)
        time.sleep(0.3)
        return "graph"

    async def scenario():
        run, key = types.SimpleNamespace(network=network), ("outlives",)
        began, build = route._build(key, run, None)
        listener = asyncio.ensure_future(anext(route._beats(began, build, 1), None))
        await asyncio.sleep(0.05)
        listener.cancel()                                  # the client is gone
        assert route._build(key, run, None)[1] is build    # the next one joins
        assert await build == "graph"
        route._CACHE._items.clear()
        assert await route._at_hand(key) == "graph"        # and any worker has it

    asyncio.run(scenario())
    assert builds == [None]


def test_workers_build_a_graph_once_between_them(monkeypatch):
    monkeypatch.setattr(route, "WAIT_SECONDS", 0.05)
    builds = []

    def network(newest):
        builds.append(newest)
        time.sleep(0.5)
        return "graph"

    # `_made` is what each process runs: nothing of `_CACHE` or `_BUILDS` in it.
    run, key = types.SimpleNamespace(network=network), ("once", uuid.uuid4().hex)
    with ThreadPoolExecutor(3) as workers:
        assert list(workers.map(lambda _: route._made(key, run, None), range(3))) == ["graph"] * 3
    assert builds == [None]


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
