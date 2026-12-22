"""Asking a run who did what — ``who: what: where: when: says:`` (graph/gql.py)
and the answer told back in words (graph/acts.py).

Real Postgres, rolled back per test. The schema is in words of its own —
``vorgaenge`` with an ``absender`` and an ``ort``, ``zahlungen`` with a ``von``
and an ``an`` — because nothing here may know what a schema calls things: a
question reads whatever the sections bind as people, place, date and category.
"""
from __future__ import annotations

import asyncio
import json
import types
import uuid

import pytest
from sqlalchemy import text
from sqlmodel import Session

import app.models  # noqa: F401 — every mapper
from app.api.modules.annotation import overview as ov
from app.api.modules.annotation.query import AnnotationQuery
from app.api.modules.graph import acts, gql
from app.api.modules.graph.models import EntityDecision
from app.core.config import settings
from app.core.db import engine
from app.core.filters import FieldCondition, FilterSet
from app.tests.test_graph_stream import (  # noqa: F401 — fixtures
    _annotation, _asset, _infospace, _run, _schema_with, _user, db, pg_engine,
)


def entity(t: str) -> dict:
    return {"type": "object", "x-entityField": True, "x-entityType": t,
            "properties": {"name": {"type": "string"}, "type": {"type": "string"}}}


def many(items: dict, **more) -> dict:
    return {"type": "array", "items": items, **more}


CONTRACT = {"type": "object", "properties": {"document": {"type": "object", "properties": {
    "leute": many(entity("Person")),
    "orte": many(entity("Location")),
    "vorgaenge": many({"type": "object", "properties": {
        "art": {"type": "string", "enum": ["treffen", "anruf", "oeffentliche_rede"]},
        "stand": {"type": "string", "enum": ["geplant", "geschehen"]},
        "absender": many(entity("Person")),
        "gegenueber": many(entity("Person")),
        "ort": entity("Location"),
        "am": {"type": "string", "format": "date"},
        "beleg": {"type": "object", "properties": {"text_spans": many({"type": "object"})}},
    }}, **{"x-graph": {"about": "self", "node_type_path": "art", "time": {"start": "am"},
                       "place": {"at": "ort.name"}, "evidence": {"path": "beleg"}}}),
    "zahlungen": many({"type": "object", "properties": {
        "von": entity("Person"), "an": entity("Person"),
        "gebucht": {"type": "string", "format": "date"}, "zweck": {"type": "string"},
    }}, **{"x-graph": {"about": "self", "node_type": "Zahlung", "time": {"start": "gebucht"}}}),
}}}}


def person(name: str) -> dict:
    return {"name": name, "type": "Person"}


def act(art: str, by: list[str], to: list[str] = (), at: str | None = None,
        am: str | None = None, wortlaut: str = "") -> dict:
    return {"art": art, "absender": [person(n) for n in by], "gegenueber": [person(n) for n in to],
            "ort": {"name": at, "type": "Location"} if at else None, "am": am, "stand": "geschehen",
            "beleg": {"text_spans": [{"text_snippet": wortlaut}]}}


def doc(*vorgaenge: dict, zahlungen: list[dict] = ()) -> dict:
    return {"document": {"vorgaenge": list(vorgaenge), "zahlungen": list(zahlungen)}}


@pytest.fixture(autouse=True)
def _nothing_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(acts._SHELF, "_dir", tmp_path)


def written(db, uid: int, iid: int) -> types.SimpleNamespace:
    """A run of four articles."""
    sid = _schema_with(db, iid, uid, CONTRACT)
    run = _run(db, iid, uid, "r")
    rows = {
        "A1": doc(act("treffen", ["Angela Merkel"], ["Barack Obama"], "Berlin", "2026-03-04", "sie trafen sich"),
                  act("anruf", ["Angela Merkel"], ["Jürgen Müller"], None, "2025-11-02", "am Telefon")),
        "A2": doc(act("treffen", ["Barack Obama"], ["Edi Rama"], "Tirana", "2026-05", "in Tirana"),
                  act("oeffentliche_rede", ["Barack Obama"], [], "Berlin", None, "Yes we can")),
        "A3": doc(act("anruf", ["Jürgen Müller"], ["Barack Obama"], None, "2024", "kurz"),
                  zahlungen=[{"von": person("Angela Merkel"), "an": person("Edi Rama"),
                              "gebucht": "2026-01-15", "zweck": "Reise nach Iran"}]),
        "A4": doc(act("anruf", ["Iran"], ["Edi Rama"], None, "2026-02-01", "über Merkel"),
                  act("oeffentliche_rede", ["Barack Obama"], [], None, "2023-07-01", "allein")),
    }
    assets, anns = {}, {}
    for name, value in rows.items():
        assets[name] = _asset(db, iid, uid, name)
        anns[name] = _annotation(db, iid, uid, run, sid, assets[name], value)
    db.flush()
    access = types.SimpleNamespace(infospace_id=iid, scope=None)
    return types.SimpleNamespace(
        db=db, iid=iid, run=run, assets=assets, anns=anns, names={v: k for k, v in anns.items()},
        scope=lambda: ov.open_scope(db, access, run))


@pytest.fixture
def world(db):
    uid = _user(db, "ask")
    return written(db, uid, _infospace(db, uid, "ask"))


def ask(w, q: str) -> set[tuple[str, str | None, str]]:
    """The acts a question finds: what, when, and the article that tells it."""
    return {(a.what, a.start and a.start[:10], w.names[a.annotations[0]]) for a in acts.answer(w.scope(), q).acts}


def decide(w, a: str, b: str, name: str | None = None) -> None:
    """The resolver's word that two people are one, *a*'s name kept."""
    w.db.add(EntityDecision(
        infospace_id=w.iid, run_id=w.run, a_name=a, a_type="Person", b_name=b, b_type="Person",
        pair_key=f"{a}|{b}", reason="contains", status="merged", keep="a", name=name))
    w.db.flush()


MET = ("treffen", "2026-03-04", "A1")
CALLED_MULLER = ("anruf", "2025-11-02", "A1")
IN_TIRANA = ("treffen", "2026-05", "A2")
SPOKE = ("oeffentliche_rede", None, "A2")
MULLER_CALLED = ("anruf", None, "A3")         # a year alone is asked for, and not drawn as a date
PAID = ("Zahlung", "2026-01-15", "A3")
IRAN_CALLED = ("anruf", "2026-02-01", "A4")
ALONE = ("oeffentliche_rede", "2023-07-01", "A4")


# ─── Who, what, where, when, says ───────────────────────────────────────────


@pytest.mark.parametrize("q, found", [
    ('who:"Angela Merkel"', [MET, CALLED_MULLER, PAID]),                # any role of any section
    ('who:"Angela Merkel" when:2026', [MET, PAID]),
    ("who:Obama where:Berlin", [MET, SPOKE]),
    ("who:Obama what:treffen where:Berlin", [MET]),
    ("who:Obama who:Merkel", [MET]),                                     # one act naming both
    ("who:Merkel,Rama when:2026", [MET, IN_TIRANA, PAID, IRAN_CALLED]),  # either
    ("what:anruf,treffen when:2026-02..2026-03", [MET, IRAN_CALLED]),
    ("when:..2025", [CALLED_MULLER, MULLER_CALLED, ALONE]),              # what gives no date is out
    ("what:oeffentliche-rede", [SPOKE, ALONE]),                          # however it is written
    ('says:"nach Iran"', [PAID]),
    ("who:Obama where:Paris", []),
])
def test_a_question_finds_its_acts_whatever_the_schema_calls_them(world, q, found):
    assert ask(world, q) == set(found)


def test_a_name_is_whole_words_with_accents_optional(world):
    assert ask(world, "who:Iran") == {IRAN_CALLED}          # not Tirana, not the purpose of a payment
    assert ask(world, "who:muller") == {CALLED_MULLER, MULLER_CALLED}
    assert ask(world, 'who:"jurgen  müller" when:2024') == {MULLER_CALLED}


def test_a_name_is_every_spelling_the_run_holds_to_be_it(world):
    """Its aliases and the resolver's merges in effect, through chains — each
    exactly as it stands: who is known as Rama is not every Rama."""
    world.db.execute(text("UPDATE annotationrun SET views_config = CAST(:v AS json) WHERE id = :r"), {
        "r": world.run, "v": json.dumps({"aliases": [{"field_path": "document.leute[*]", "entries": [
            {"keep": "Bundeskanzlerin", "names": ["Angela Merkel"]}]}]})})
    assert ask(world, "who:Bundeskanzlerin") == {MET, CALLED_MULLER, PAID}
    decide(world, "Der Vermittler", "Jürgen Müller")
    decide(world, "Müller senior", "Der Vermittler", name="J. Müller")
    assert ask(world, "who:Vermittler") == {CALLED_MULLER, MULLER_CALLED}
    decide(world, "Premier", "Rama")
    assert ask(world, "who:Premier") == set()
    found = acts.answer(world.scope(), "who:Vermittler")
    assert dict(found.company["Person"])["J. Müller"] == 2       # told by the name it goes by


def test_between_two_is_what_joins_both(world):
    """Not what either does alone: a speech to nobody, nowhere, connects nobody.
    One in a city the other is met in does."""
    q = acts.question(["Angela Merkel", "Barack Obama"], between=True)
    assert q == 'who:"Angela Merkel","Barack Obama" from:"Angela Merkel" from:"Barack Obama" hops:1'
    found = acts.answer(world.scope(), q)
    assert ask(world, q) == {MET, CALLED_MULLER, IN_TIRANA, SPOKE, MULLER_CALLED, PAID}
    assert {(name, tuple(counts)) for name, _, counts in found.between} == {
        ("Jürgen Müller", (1, 1)), ("Edi Rama", (1, 1)), ("Berlin", (1, 2))}
    decide(world, "Angela Merkel", "Iran")
    assert IRAN_CALLED in ask(world, q)                 # she is there under that name too


# ─── Told ───────────────────────────────────────────────────────────────────


def test_an_answer_says_who_in_which_role_where_and_in_which_document(world):
    found = acts.answer(world.scope(), "who:Obama who:Merkel")
    [it] = found.acts
    assert it.who["absender"] == ["Angela Merkel"] and it.who["gegenueber"] == ["Barack Obama"]
    assert it.where == ["Berlin"] and it.quote == "sie trafen sich"
    assert found.documents[world.anns["A1"]] == (world.assets["A1"], "A1")
    said = acts.told(found)
    assert "absender: Angela Merkel" in said and "gegenueber: Barack Obama" in said
    assert "2026-03-04" in said and f"A1 (asset {world.assets['A1']})" in said
    [row] = acts.card(found)["acts"]
    assert row["who"] == {"absender": ["Angela Merkel"], "gegenueber": ["Barack Obama"]}
    assert (row["what"], row["says"]) == ("treffen", ["geschehen"])
    assert row["where"] == ["Berlin"] and row["documents"] == [{"asset": world.assets["A1"], "title": "A1"}]


def test_what_was_not_understood_is_told_not_passed_off_as_nothing_found(world):
    """A token the language owns that cannot be read is searched for as a
    name, and finds nothing — like a true no, unless it says so."""
    assert gql.parse("who:Obama when:2026 hops:2").notes == []
    [note] = gql.parse("who:Obama when:20xx").notes
    assert note.startswith("when:20xx was not understood") and "when:2024..2026-03" in note
    assert len(gql.parse("ANY(who:Obama, hops:2-orgin) -who:Merkel").notes) == 2
    found = acts.answer(world.scope(), "who:Obama when:October")
    assert not found.acts and found.notes == acts.card(found)["notes"] != []
    assert acts.told(found).splitlines()[1].startswith("Not understood: when:October")
    assert acts.answer(world.scope(), "who:Obama").notes == []


def test_where_little_is_found_it_says_what_there_is_of_the_name(world):
    found = acts.answer(world.scope(), "who:Obama what:anruf when:2026")
    assert not found.acts and {a.what for a in found.around.acts} == {"treffen", "anruf", "oeffentliche_rede"}
    assert "The same names in anything at all: 5 acts" in acts.told(found)
    assert acts.answer(world.scope(), "who:Nobody").around is None


@pytest.mark.parametrize("asked, q", [
    (dict(who=["Obama"], where="Berlin"), 'who:"Obama" where:"Berlin"'),
    (dict(who=["A|B", "C"], when="2024..2026-03"), 'who:"A","B" who:"C" when:2024..2026-03'),
    (dict(who=['Al "Scarface" Capone'], what="meeting, visit"), 'who:"Al Scarface Capone" what:"meeting","visit"'),
    (dict(who=["A", "B"], between=True, types=["Organization"]),
     'who:"A","B" from:"A" from:"B" hops:1 type:"Organization"'),
    (dict(who=["A"], between=True), 'who:"A"'),
    (dict(), ""),
])
def test_a_question_is_one_query(asked, q):
    assert acts.question(**asked) == q


# ─── Reading a run in windows ───────────────────────────────────────────────


def test_windows_follow_the_pace_and_open_only_what_can_answer(world, monkeypatch):
    """Newest first, each annotation once; a condition on the whole annotation
    keeps it closed altogether."""
    import app.api.modules.annotation.query as module

    uid = world.db.execute(text("SELECT user_id FROM annotationrun WHERE id = :r"), {"r": world.run}).scalar()
    sid = world.db.execute(text("SELECT schema_id FROM annotation WHERE run_id = :r"), {"r": world.run}).scalar()
    for k in range(60):
        _annotation(world.db, world.iid, uid, world.run, sid, _asset(world.db, world.iid, uid, f"B{k}"),
                    doc(act("anruf", [f"Ann {k}"], ["Bob"])))
    monkeypatch.setattr(module, "FIRST_WINDOW", 4)

    def sizes(**how) -> list[int]:
        aq = AnnotationQuery(world.db, world.iid).runs([world.run])
        pages = list(aq.scan(["document.vorgaenge"], **how))
        read = [list(docs) for docs, _, _ in pages]
        flat = [a for page in read for a in page]
        assert len(flat) == len(set(flat)) == 64
        assert all(min(a) > max(b) for a, b in zip(read, read[1:]))
        # Each says how many are still to come.
        assert [left for _, _, left in pages] == [64 - sum(map(len, read[:k + 1])) for k in range(len(read))]
        return [len(page) for page in read]

    assert sizes(beat=3600) == [4, 8, 16, 32, 4]        # all the time in the world: twice as many each
    assert sizes(beat=0)[:3] == [4, 1, 1]                # none: one by one, and still done
    assert sizes(window=3, beat=3600)[:2] == [3, 3]      # never above what was asked for

    aq = AnnotationQuery(world.db, world.iid).runs([world.run])
    merkel = FilterSet(conditions=[FieldCondition(path="$", operator="names", value=["Merkel"])])
    pages = list(aq.scan(["document.vorgaenge"], only=[merkel]))
    assert {world.names[a] for docs, _, _ in pages for a in docs} == {"A4", "A3", "A1"}
    assert pages[-1][2] == 0                            # of those that can answer, not of the run


def test_conditions_join_by_or_where_they_say_so(world):
    def rows(logic: str) -> int:
        either = FilterSet(logic=logic, conditions=[
            FieldCondition(path="document.vorgaenge[*].absender[*]", operator="names", value=["Edi Rama", "Iran"]),
            FieldCondition(path="document.vorgaenge[*].art", operator="eq", value="treffen"),
        ])
        aq = AnnotationQuery(world.db, world.iid).runs([world.run]).filter(either)
        return sum(len(rows) for _, rows, _ in aq.scan(["document.vorgaenge"]))

    assert rows("or") == 3 and rows("and") == 0


# ─── Asked by the network, and by the chat ──────────────────────────────────


@pytest.fixture(scope="module")
def committed(infospace_factory, user_id):
    """The same run where the app's own sessions see it."""
    iid = infospace_factory(f"Ask {uuid.uuid4().hex[:6]}", user_id)
    with Session(engine) as session:
        w = written(session, user_id, iid)
        session.commit()
    return w


def _stream(client, headers, w, q: str | None = None) -> list[dict]:
    """The events of the run's network."""
    with client.stream("POST", f"{settings.API_V1_STR}/infospaces/{w.iid}/runs/{w.run}/network",
                       headers=headers, json={"follow": False, "q": q}) as r:
        return [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]


def _network(client, headers, w) -> dict[str, str]:
    """The run's whole network: node → its name."""
    nodes = [e["nodes"] for e in _stream(client, headers, w) if "nodes" in e]
    return {i: n for part in nodes for i, n in zip(part["id"], part["name"])}


def test_a_narrowed_network_counts_against_what_it_reads(client, headers, committed):
    """How far it is, of the annotations that can answer — and what of the
    query was not understood, before anything is read."""
    frame, *parts = _stream(client, headers, committed, "who:Merkel")
    assert frame["totals"]["annotations"] == 4 and frame["notes"] == []
    assert [(e["meta"]["read"], e["meta"]["of"]) for e in parts if "meta" in e][-1] == (3, 3)
    frame, *_ = _stream(client, headers, committed, "who:Merkel when:20xx")
    assert len(frame["notes"]) == 1 and "when:20xx" in frame["notes"][0]


def test_what_a_question_finds_are_nodes_of_the_network(client, headers, committed, monkeypatch):
    w, url = committed, f"{settings.API_V1_STR}/infospaces/{committed.iid}/runs/{committed.run}/network/find"
    whole = _network(client, headers, w)
    found = client.post(url, headers=headers, json={"q": "who:Obama who:Merkel"}).json()
    assert not found["capped"] and found["notes"] == []
    assert client.post(url, headers=headers, json={"q": "who:Obama when:soon"}).json()["notes"]
    assert {whole[i] for i in found["nodes"]} >= {"Angela Merkel", "Barack Obama", "Berlin"}
    # Read once: asked again, it is what was kept.
    monkeypatch.setattr(acts, "answer", lambda *a: pytest.fail("read twice"))
    assert client.post(url, headers=headers, json={"q": "who:Obama who:Merkel"}).json() == found
    assert client.post(url, headers=headers, json={"q": ""}).status_code == 422
    assert client.post(url.replace(f"/runs/{w.run}/", "/runs/0/"), headers=headers, json={"q": "who:A"}).status_code == 404


def test_the_chat_asks_and_the_network_shows_it(committed, user_id, monkeypatch):
    from app.api.modules.conversational_intelligence.mcp_server import server

    monkeypatch.setattr(server, "get_access_token", lambda: types.SimpleNamespace(
        claims={"sub": str(user_id), "infospace_id": committed.iid}))
    ask_run = getattr(server.ask_run, "fn", server.ask_run)

    def call(**asked):
        out = asyncio.run(ask_run(None, **asked))
        return out.content[0].text, out.structured_content

    said, shown = call(run_id=committed.run, who=["Obama", "Merkel"], title="Merkel and Obama")
    assert "treffen" in said and shown["kind"] == "answer" and shown["total"] == 1
    assert [d["command"] for d in shown["ui_directive"]] == ["navigate", "runner:open", "dashboard:show", "graph:ask"]
    assert shown["ui_directive"][-1]["payload"] == {
        "run_id": committed.run, "q": 'who:"Obama" who:"Merkel"', "name": "Merkel and Obama"}
    said, shown = call(run_id=committed.run, who=["Nobody"], when="2026")
    assert said.startswith("0 acts") and "ui_directive" not in shown and shown["title"] == "Nobody, 2026"
    assert "run_id" in call(who=["Obama"])[0] and call(run_id=0, who=["Obama"])[1]["error"]


def test_the_chat_is_told_the_words_a_run_sorts_its_rows_in():
    from app.api.modules.conversational_intelligence.services.conversation_service import _categories

    run = types.SimpleNamespace(target_schemas=[types.SimpleNamespace(output_contract=CONTRACT)])
    assert _categories(run) == "art: treffen, anruf, oeffentliche_rede; stand: geplant, geschehen"
