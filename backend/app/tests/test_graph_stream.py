"""Tests for modules/graph/stream.py — chunked graph streaming."""
from __future__ import annotations

import asyncio
import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from app.api.modules.annotation.query import AnnotationQuery
from app.api.modules.graph.stream import (
    AnnotationGraphSource,
    collect_graph,
    stream_graph,
)
from app.core.filters import FieldCondition, FilterSet


@pytest.fixture(scope="module")
def pg_engine():
    from app.core.config import settings
    return create_engine(str(settings.SQLALCHEMY_DATABASE_URI), echo=False)


@pytest.fixture
def db(pg_engine):
    connection = pg_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    yield session
    session.close()
    transaction.rollback()
    connection.close()


def _user(db, suffix: str) -> int:
    result = db.execute(
        text(
            "INSERT INTO \"user\" (email, hashed_password, is_active, is_superuser, "
            "email_verified, full_name, created_at, updated_at) "
            "VALUES (:email, 'x', true, false, true, 'T', now(), now()) "
            "ON CONFLICT (email) DO UPDATE SET email=EXCLUDED.email RETURNING id"
        ),
        {"email": f"gs_{suffix}@t.local"},
    )
    return int(result.scalar())


def _infospace(db, uid: int, name: str) -> int:
    result = db.execute(
        text(
            "INSERT INTO infospace (name, owner_id, uuid, created_at) "
            "VALUES (:n, :u, gen_random_uuid()::text, now()) RETURNING id"
        ),
        {"n": name, "u": uid},
    )
    return int(result.scalar())


def _schema(db, iid: int, uid: int, name: str = "s") -> int:
    result = db.execute(
        text(
            "INSERT INTO annotationschema (name, description, output_contract, instructions, "
            "infospace_id, user_id, version, is_active, uuid, created_at, updated_at) "
            "VALUES (:n, 'd', '{}'::jsonb, 'i', :iid, :uid, '1.0', true, "
            "gen_random_uuid()::text, now(), now()) RETURNING id"
        ),
        {"n": name, "iid": iid, "uid": uid},
    )
    return int(result.scalar())


def _schema_with(db, iid: int, uid: int, contract: dict, name: str = "s") -> int:
    """A schema carrying a real ``output_contract``.

    Role inference reads the contract, so any test of it needs more than the
    ``'{}'`` the plain ``_schema`` helper writes.
    """
    import json as _json
    result = db.execute(
        text(
            "INSERT INTO annotationschema (name, description, output_contract, instructions, "
            "infospace_id, user_id, version, is_active, uuid, created_at, updated_at) "
            "VALUES (:n, 'd', CAST(:c AS jsonb), 'i', :iid, :uid, '1.0', true, "
            "gen_random_uuid()::text, now(), now()) RETURNING id"
        ),
        {"n": name, "c": _json.dumps(contract), "iid": iid, "uid": uid},
    )
    return int(result.scalar())


def _entity_prop(entity_type: str) -> dict:
    """The shape ``adapters.ts:buildEntityObjectSchema`` emits."""
    return {
        "type": "object",
        "x-entityField": True,
        "x-entityType": entity_type,
        "properties": {
            "name": {"type": "string"},
            "type": {"type": "string", "x-entityTypeDeclared": entity_type},
        },
    }


def _run(db, iid: int, uid: int, name: str) -> int:
    result = db.execute(
        text(
            "INSERT INTO annotationrun (name, description, configuration, "
            "infospace_id, user_id, status, uuid, created_at, updated_at, "
            "include_parent_context, context_window, trigger_type, run_type, "
            "follow_on_version_change) "
            "VALUES (:n, 'd', '{}'::jsonb, :iid, :uid, 'PENDING', "
            "gen_random_uuid()::text, now(), now(), false, 0, 'MANUAL', 'ONE_OFF', false) "
            "RETURNING id"
        ),
        {"n": name, "iid": iid, "uid": uid},
    )
    return int(result.scalar())


def _asset(db, iid: int, uid: int, title: str) -> int:
    result = db.execute(
        text(
            "INSERT INTO asset (title, kind, infospace_id, user_id, bundle_ids, "
            "uuid, processing_status, stub, created_at, updated_at) "
            "VALUES (:t, 'ARTICLE', :iid, :uid, CAST(:bids AS int[]), "
            "gen_random_uuid()::text, 'READY', false, now(), now()) RETURNING id"
        ),
        {"t": title, "iid": iid, "uid": uid, "bids": []},
    )
    return int(result.scalar())


def _annotation(db, iid, uid, run_id, schema_id, asset_id, value):
    import json as _json
    result = db.execute(
        text(
            "INSERT INTO annotation (run_id, schema_id, asset_id, value, status, "
            "infospace_id, user_id, timestamp, uuid, created_at, updated_at) "
            "VALUES (:r, :s, :a, CAST(:v AS jsonb), 'SUCCESS', :iid, :uid, now(), "
            "gen_random_uuid()::text, now(), now()) RETURNING id"
        ),
        {"r": run_id, "s": schema_id, "a": asset_id, "v": _json.dumps(value), "iid": iid, "uid": uid},
    )
    return int(result.scalar())


@pytest.fixture
def fixture_annotations(db):
    uid = _user(db, "stream")
    iid = _infospace(db, uid, "graph-stream")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    # Create 6 annotations each with 1 triplet — 12 unique entities
    for i in range(6):
        _annotation(db, iid, uid, r, sid, a, {
            "triplets": [
                {"subject_name": f"S{i}", "subject_type": "person",
                 "predicate": "knows",
                 "object_name": f"O{i}", "object_type": "org"},
            ]
        })
    return {"iid": iid, "uid": uid, "run": r}


async def _drain(it):
    return [c async for c in it]


def test_annotation_source_yields_chunks_progressively(db, fixture_annotations):
    f = fixture_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    chunks = asyncio.run(_drain(
        stream_graph(db, f["iid"], source, top_n_nodes=None, top_n_edges=None, chunk_size=3)
    ))

    assert len(chunks) >= 2  # 6 rows / chunk_size=3 → 2+ chunks
    total_nodes = sum(len(c.nodes) for c in chunks)
    total_edges = sum(len(c.edges) for c in chunks)
    assert total_nodes == 12  # 6 subjects + 6 objects, all unique
    assert total_edges == 6


def test_top_n_nodes_caps_stream(db, fixture_annotations):
    f = fixture_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    chunks = asyncio.run(_drain(
        stream_graph(db, f["iid"], source, top_n_nodes=4, top_n_edges=None, chunk_size=3)
    ))
    total_nodes = sum(len(c.nodes) for c in chunks)
    assert total_nodes <= 6  # First chunk carries ~6 nodes, cap stops emission


def test_collect_graph_drains_stream(db, fixture_annotations):
    f = fixture_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    result = asyncio.run(collect_graph(
        db, f["iid"], source, top_n_nodes=None, top_n_edges=None, chunk_size=3,
    ))
    assert len(result.nodes) == 12
    assert len(result.edges) == 6


def test_scope_empty_yields_nothing(db, fixture_annotations):
    f = fixture_annotations
    from app.api.modules.identity_infospace_user.access import PackageScope
    aq = AnnotationQuery(db, f["iid"]).scope(PackageScope())  # empty scope
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    chunks = asyncio.run(_drain(
        stream_graph(db, f["iid"], source, top_n_nodes=None, chunk_size=3)
    ))
    assert chunks == []


def test_annotation_query_graph_stream_delegates(db, fixture_annotations):
    """AnnotationQuery.graph_stream() exposes stream_graph via delegation."""
    f = fixture_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    chunks = asyncio.run(_drain(aq.graph_stream("triplets", chunk_size=3)))
    assert len(chunks) >= 2


# ─── regression: cross-window edge dedup + cursor over multi-triplet rows ──


def test_cross_window_edges_dedup(db):
    """Repeated triplets across windows count as ONE edge.

    Earlier per-window slotting emitted N edges for the same (subj, pred,
    obj) seen in N windows, inflating ``edge_count`` and tripping the
    ``top_n_edges`` cap on duplicates rather than unique edges.
    """
    uid = _user(db, "rep")
    iid = _infospace(db, uid, "graph-rep")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    # 10 annotations, every one carrying the SAME single triplet. With
    # chunk_size=3 the source yields 4 windows; the buggy implementation
    # produced 10 edges (one per row, deduped only within a window),
    # whereas the right answer is one edge with weight=10.
    for _ in range(10):
        _annotation(db, iid, uid, r, sid, a, {
            "triplets": [
                {"subject_name": "X", "subject_type": "person",
                 "predicate": "likes",
                 "object_name": "Y", "object_type": "org"},
            ]
        })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=3,
    ))
    assert len(result.nodes) == 2  # X and Y
    assert len(result.edges) == 1
    assert result.edges[0].weight == 10  # aggregated across all windows


def test_edges_carry_their_source_annotation_ids(db):
    """An edge reports which annotations produced it, unioned across rows.

    Nodes have always carried ``source_annotation_ids``; edges accumulated the
    same set in their slot and dropped it on the floor. Anything wanting "which
    documents produced this edge" therefore had to re-match the edge against
    raw annotation payloads by ``(subject, predicate, object)`` LABEL — which
    describes exactly one legacy contract and silently returns nothing for
    every other, so the panel's document counters read a confident 0 on any
    observation-model run.
    """
    uid = _user(db, "prov")
    iid = _infospace(db, uid, "graph-prov")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    shared = [
        _annotation(db, iid, uid, r, sid, a, {
            "triplets": [
                {"subject_name": "X", "subject_type": "person",
                 "predicate": "likes",
                 "object_name": "Y", "object_type": "org"},
            ]
        })
        for _ in range(3)
    ]
    lone = _annotation(db, iid, uid, r, sid, a, {
        "triplets": [
            {"subject_name": "X", "subject_type": "person",
             "predicate": "avoids",
             "object_name": "Z", "object_type": "org"},
        ]
    })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=2,
    ))

    by_pred = {e.predicate: e for e in result.edges}
    # Unioned across windows (chunk_size=2 splits these), sorted, deduped.
    assert by_pred["likes"].source_annotation_ids == sorted(shared)
    assert by_pred["avoids"].source_annotation_ids == [lone]


def test_cap_counts_unique_edges_not_emissions(db):
    """``top_n_edges`` caps unique edges, not emission rows.

    Regression: with heavy duplication, the old implementation hit the cap
    via duplicate emissions and returned far fewer than ``top_n_edges`` of
    actual unique edges. This test seeds 9 unique triplets, each repeated 3x
    across 3 annotations (27 rows total). With ``top_n_edges=5`` the engine
    must cap at 5 *unique* edges — 5 distinct (subj, pred, obj) keys.
    """
    uid = _user(db, "uniq")
    iid = _infospace(db, uid, "graph-uniq")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    for _ in range(3):
        for i in range(9):
            _annotation(db, iid, uid, r, sid, a, {
                "triplets": [
                    {"subject_name": f"S{i}", "subject_type": "person",
                     "predicate": "knows",
                     "object_name": f"O{i}", "object_type": "org"},
                ]
            })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=5, chunk_size=4,
    ))
    # Cap is exactly 5 unique edges (not 5 emissions of dupes).
    edge_keys = {(e.source, e.predicate, e.target) for e in result.edges}
    assert len(edge_keys) == 5


def test_normalized_dedup_preserves_display_casing(db):
    """``dedup='normalized'`` merges casing variants but renders them in
    the first-seen original case.

    Regression: the old code lowercased names in ``windows()`` before they
    reached the slot, so even though dedup correctly merged "Apple Inc."
    and "apple inc." into one edge, both came back to the wire as
    ``apple inc.``. Display strings should respect the source data.
    """
    uid = _user(db, "case")
    iid = _infospace(db, uid, "graph-case")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    # The newer annotation (higher a.id) is read first under
    # ORDER BY a.id DESC, so insert the original-case row LAST — it wins
    # first-seen and drives the display.
    _annotation(db, iid, uid, r, sid, a, {
        "triplets": [
            {"subject_name": "karyna shuliak", "subject_type": "person",
             "predicate": "associated_with",
             "object_name": "jeffrey epstein", "object_type": "person"},
        ],
    })
    _annotation(db, iid, uid, r, sid, a, {
        "triplets": [
            {"subject_name": "Karyna Shuliak", "subject_type": "PERSON",
             "predicate": "ASSOCIATED_WITH",
             "object_name": "Jeffrey Epstein", "object_type": "PERSON"},
        ],
    })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(
        query=aq, triplet_field="triplets", dedup="normalized",
    )
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=10,
    ))

    assert len(result.edges) == 1, "casing variants must collapse into one edge"
    edge = result.edges[0]
    assert edge.weight == 2, "edge accumulates weight across both rows"
    # Predicate and node names render in original casing (first-seen by
    # a.id DESC = the newer annotation).
    assert edge.predicate == "ASSOCIATED_WITH"
    names = {n.name for n in result.nodes}
    assert names == {"Karyna Shuliak", "Jeffrey Epstein"}


def test_lateral_resolves_unwrapped_document_envelope(db):
    """``triplet_field='document.triplets[*]'`` works when data is stored at root.

    The annotation runner merges ``document.{...}`` fields into the
    annotation root before persisting, so a schema declared with
    ``document.triplets`` lands in storage as top-level ``triplets``.
    The LATERAL must COALESCE across (a) literal-dotted-key, (b) nested,
    AND (c) unwrapped-root forms — the third case is the one that bit
    real runs (see Run 1597 / epstein_network_schema). Regression for
    that fix.
    """
    uid = _user(db, "unw")
    iid = _infospace(db, uid, "graph-unw")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    # Schema declares document.triplets; runner unwraps into root.
    _annotation(db, iid, uid, r, sid, a, {
        "summary": "x",
        "triplets": [
            {"subject_name": "P", "subject_type": "person",
             "predicate": "knows",
             "object_name": "Q", "object_type": "org"},
        ],
    })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(query=aq, triplet_field="document.triplets")

    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=10,
    ))
    assert len(result.edges) == 1
    assert len(result.nodes) == 2


# ─── regression: panel filters apply in graph mode (#3) ───────────────────


def test_filter_on_non_triplet_array_field_narrows_graph(db):
    """A filter on a *non-triplet* array-of-primitives field narrows the graph.

    Regression: graph mode always joins the triplet lateral
    (``element_alias="triplet"``), so a filter on a different array
    (``keywords[*]``) used to misroute to the scalar branch. For an
    array-of-primitives the scalar branch raised
    ``ValueError("No field after [*]")`` → the whole graph request 500'd.
    The EXISTS-subquery branch now handles any non-active explosion, so the
    filter narrows annotations exactly as it does on rows/table panels.
    """
    uid = _user(db, "flt_prim")
    iid = _infospace(db, uid, "graph-flt-prim")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    _annotation(db, iid, uid, r, sid, a, {
        "keywords": ["climate", "policy"],
        "triplets": [
            {"subject_name": "EPA", "subject_type": "org",
             "predicate": "regulates",
             "object_name": "Emissions", "object_type": "topic"},
        ],
    })
    _annotation(db, iid, uid, r, sid, a, {
        "keywords": ["sports"],
        "triplets": [
            {"subject_name": "Team", "subject_type": "org",
             "predicate": "plays",
             "object_name": "Game", "object_type": "event"},
        ],
    })

    aq = (AnnotationQuery(db, iid).scope(None).runs([r])
          .filter(FilterSet(conditions=[
              FieldCondition(path="keywords[*]", operator="eq", value="climate"),
          ])))
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=10,
    ))

    # Only the climate-tagged annotation's triplet survives.
    assert len(result.edges) == 1
    assert {n.name for n in result.nodes} == {"EPA", "Emissions"}


def test_filter_on_array_of_objects_narrows_graph(db):
    """A filter on a non-triplet array-of-objects subfield narrows the graph.

    The silent-empty half of the same regression: array-of-objects on the
    scalar branch produced SQL matching nothing, so any such filter blanked
    the graph instead of narrowing it.
    """
    uid = _user(db, "flt_obj")
    iid = _infospace(db, uid, "graph-flt-obj")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    _annotation(db, iid, uid, r, sid, a, {
        "mentions": [{"name": "Alice"}, {"name": "Bob"}],
        "triplets": [
            {"subject_name": "Alice", "subject_type": "person",
             "predicate": "met",
             "object_name": "Bob", "object_type": "person"},
        ],
    })
    _annotation(db, iid, uid, r, sid, a, {
        "mentions": [{"name": "Carol"}],
        "triplets": [
            {"subject_name": "Carol", "subject_type": "person",
             "predicate": "met",
             "object_name": "Dave", "object_type": "person"},
        ],
    })

    aq = (AnnotationQuery(db, iid).scope(None).runs([r])
          .filter(FilterSet(conditions=[
              FieldCondition(path="mentions[*].name", operator="eq", value="Alice"),
          ])))
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=10,
    ))

    assert len(result.edges) == 1
    assert {n.name for n in result.nodes} == {"Alice", "Bob"}


def test_filter_on_triplet_subfield_filters_elements(db):
    """A filter on the triplet field's own subfield filters individual triplets.

    Exercises the ``active_explosion`` normalization: graph callers pass the
    raw triplet field with the ``[*]`` marker (``triplets[*]``), while
    ``ExplosionPath.array_field`` is stripped. Without normalization the
    equality never holds and the condition falls through to EXISTS
    (annotation-level) instead of filtering the lateral element. With it,
    the matching branch filters each triplet individually.
    """
    uid = _user(db, "flt_sub")
    iid = _infospace(db, uid, "graph-flt-sub")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    _annotation(db, iid, uid, r, sid, a, {
        "triplets": [
            {"subject_name": "A", "subject_type": "person",
             "predicate": "knows",
             "object_name": "B", "object_type": "person"},
            {"subject_name": "C", "subject_type": "person",
             "predicate": "owns",
             "object_name": "D", "object_type": "org"},
        ],
    })

    aq = (AnnotationQuery(db, iid).scope(None).runs([r])
          .filter(FilterSet(conditions=[
              FieldCondition(path="triplets[*].predicate", operator="eq", value="knows"),
          ])))
    source = AnnotationGraphSource(query=aq, triplet_field="triplets[*]")
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=10,
    ))

    # Only the "knows" triplet element survives — element-level filtering.
    assert len(result.edges) == 1
    assert {n.name for n in result.nodes} == {"A", "B"}


def test_windows_cursor_handles_overflowing_annotation(db):
    """An annotation whose triplet array exceeds ``chunk_size`` doesn't lose tail rows.

    The old cursor advanced on ``a.id`` alone — when LATERAL produced more
    rows for one annotation than the LIMIT, the next iteration's
    ``a.id < cursor`` clause skipped the rest of that annotation. The
    ordinality cursor advances on ``(a.id, ord)`` so every triplet is
    emitted exactly once.
    """
    uid = _user(db, "ovr")
    iid = _infospace(db, uid, "graph-ovr")
    sid = _schema(db, iid, uid)
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")

    # ONE annotation with 7 distinct triplets. chunk_size=3 forces the
    # cursor to straddle the array — the buggy code returned only the
    # first 3 (one window) before skipping past the annotation.
    triplets = [
        {"subject_name": f"S{i}", "subject_type": "person",
         "predicate": "knows",
         "object_name": f"O{i}", "object_type": "org"}
        for i in range(7)
    ]
    _annotation(db, iid, uid, r, sid, a, {"triplets": triplets})

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(query=aq, triplet_field="triplets")

    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None, chunk_size=3,
    ))
    assert len(result.edges) == 7  # all 7 triplets visible across windows
    assert len(result.nodes) == 14


# ─── Projection role inference (Phase 0.2) ──────────────────────────────────
#
# The picker deliberately ships ``nodes: []`` meaning "infer from the schema
# map". Before this was wired, ``resolve_projections`` ran only when
# ``projections`` was empty AND ``triplet_field`` was set, and it was always
# handed ``smap=None`` — so a UI-authored projection reached ``_project``,
# found no roles, logged a warning and was skipped. Every such projection
# produced zero atoms.


OBSERVATION_CONTRACT = {
    "type": "object",
    "properties": {
        "document": {
            "type": "object",
            "properties": {
                "observations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "statement_by": _entity_prop("Person"),
                            "directed_to": _entity_prop("Person"),
                            "claim": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}


@pytest.fixture
def observation_annotations(db):
    uid = _user(db, "infer")
    iid = _infospace(db, uid, "graph-infer")
    sid = _schema_with(db, iid, uid, OBSERVATION_CONTRACT, "obs-schema")
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")
    _annotation(db, iid, uid, r, sid, a, {
        "document": {
            "observations": [
                {
                    "statement_by": {"name": "A. Rossi", "type": "Person"},
                    "directed_to": {"name": "J. Doe", "type": "Person"},
                    "claim": "met at the house",
                },
            ]
        }
    })
    return {"iid": iid, "uid": uid, "run": r, "schema": sid}


def test_projection_with_empty_nodes_infers_roles(db, observation_annotations):
    """A projection that declares no roles resolves them from the schema map.

    This is the contract ``GraphSourcesPopover`` writes against. The projection
    names only the array; the backend is supposed to discover that
    ``statement_by`` and ``directed_to`` are the entity-shaped children.
    """
    from app.api.modules.annotation.panel_config import Projection

    f = observation_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    source = AnnotationGraphSource(
        query=aq,
        projections=[Projection(path="document.observations[*]")],
    )
    result = asyncio.run(collect_graph(
        db, f["iid"], source, top_n_nodes=None, top_n_edges=None,
    ))

    names = sorted(n.name for n in result.nodes)
    assert names == ["A. Rossi", "J. Doe"], (
        f"expected both entity children to become nodes, got {names}"
    )
    # Two roles and no predicate -> one cross-role co-occurrence edge.
    assert len(result.edges) == 1


def test_role_inference_reaches_schema_without_declared_schema_id(
    db, observation_annotations,
):
    """Schemas are discovered from the scoped annotations, not only from the
    panel's ``formula.schema_id``.

    A graph panel need not declare a schema, so the source has to be able to
    ask which contracts its annotations actually use. Without that the map is
    empty and inference silently falls back to the canonical triplet keys —
    which ``document.observations[*]`` rows do not carry.
    """
    from app.api.modules.annotation.panel_config import Projection

    f = observation_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    assert not getattr(aq, "_schema_ids", []), "fixture must not pre-declare a schema"

    source = AnnotationGraphSource(
        query=aq, projections=[Projection(path="document.observations[*]")],
    )
    smap = source._schema_map()
    paths = {n.path for n in smap.fields}
    assert "document.observations[*].statement_by" in paths
    assert "document.observations[*].directed_to" in paths


def test_resolve_is_idempotent(db, observation_annotations):
    """``_resolve`` latches — draining a source twice must not re-infer."""
    from app.api.modules.annotation.panel_config import Projection

    f = observation_annotations
    aq = AnnotationQuery(db, f["iid"]).scope(None).runs([f["run"]])
    source = AnnotationGraphSource(
        query=aq, projections=[Projection(path="document.observations[*]")],
    )
    source._resolve()
    first = [list(p.nodes) for p in source.projections]
    source._resolve()
    assert [list(p.nodes) for p in source.projections] == first


# ─── JSON / SSE parity (Phase 0.1) ──────────────────────────────────────────
#
# ``POST /view`` and ``POST /view/stream`` are two packers over one request
# body. The stream path used to build its source by hand from
# ``AnnotationQuery.graph_stream`` and silently drop ``projections`` and ``q``,
# so the same body produced a *different graph* depending on which endpoint you
# called. Both now route through ``FormulaQuery._graph_source``; this pins that.


def _formula_query(db, iid: int, run_id: int):
    from types import SimpleNamespace

    from app.api.modules.annotation.formula import Formula
    from app.api.modules.annotation.formula_query import FormulaQuery

    access = SimpleNamespace(infospace_id=iid, scope=None)
    return FormulaQuery(db, access, [run_id], Formula(id="f", name="f"))


def _drain_stream_view(fq, **kwargs):
    async def _go():
        nodes, edges = [], []
        async for chunk in fq.graph_stream_view(**kwargs):
            nodes.extend(chunk.nodes)
            edges.extend(chunk.edges)
        return nodes, edges

    return asyncio.run(_go())


def _shape(nodes, edges):
    """Order-insensitive comparison key — chunking must not change identity."""
    return (
        sorted((n.id, n.name, n.type, n.frequency) for n in nodes),
        sorted((e.source, e.target, e.predicate, e.weight) for e in edges),
    )


@pytest.mark.parametrize("params", [
    pytest.param({"triplet_field": "triplets"}, id="legacy-triplet-field"),
    pytest.param({"triplet_field": "triplets", "q": "type:person"}, id="gql-post-tier"),
    pytest.param(
        {"triplet_field": "triplets", "q": "predicate:knows"}, id="gql-row-tier",
    ),
    pytest.param(
        {"triplet_field": "triplets", "q": 'from:"S1" hops:1'}, id="gql-traversal",
    ),
])
def test_view_json_and_stream_agree(db, fixture_annotations, params):
    """One body, two endpoints, one graph."""
    f = fixture_annotations

    collected = _formula_query(db, f["iid"], f["run"]).graph_view(
        top_n_nodes=None, top_n_edges=None, **params,
    )
    streamed_nodes, streamed_edges = _drain_stream_view(
        _formula_query(db, f["iid"], f["run"]),
        top_n_nodes=None, top_n_edges=None, chunk_size=2, **params,
    )

    assert _shape(streamed_nodes, streamed_edges) == _shape(
        collected.nodes, collected.edges,
    ), f"JSON and SSE disagree for {params}"


def test_stream_view_honours_projections(db, observation_annotations):
    """The stream path reads ``projections``.

    This is the regression that mattered most: the old SSE path took only a
    ``triplet_field``, so a projections-only panel — the shape the picker
    writes — either 400'd or silently graphed the wrong array.
    """
    from app.api.modules.annotation.panel_config import Projection

    f = observation_annotations
    nodes, edges = _drain_stream_view(
        _formula_query(db, f["iid"], f["run"]),
        projections=[Projection(path="document.observations[*]")],
        top_n_nodes=None, top_n_edges=None,
    )
    assert sorted(n.name for n in nodes) == ["A. Rossi", "J. Doe"]
    assert len(edges) == 1


def test_node_type_path_reads_the_kind_off_each_row(db):
    """``node_type_path`` has to survive the SQL, not just the fan-out.

    It is what lets ONE ``observations[*]`` array carry a ``kind`` column and
    still answer ``type:Payment`` — the mechanism behind collapsing many
    near-identical sections into one labelled section.
    """
    from app.api.modules.annotation.panel_config import Projection

    uid = _user(db, "ntp")
    iid = _infospace(db, uid, "graph-ntp")
    sid = _schema_with(db, iid, uid, OBSERVATION_CONTRACT, "ntp-schema")
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")
    _annotation(db, iid, uid, r, sid, a, {
        "document": {"observations": [
            {"kind": "Payment",
             "statement_by": {"name": "Acme", "type": "Organization"}},
            {"kind": "Meeting",
             "statement_by": {"name": "Acme", "type": "Organization"}},
        ]}
    })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(
        query=aq,
        projections=[Projection(
            path="document.observations[*]", about="self",
            node_type="Act", node_type_path="kind",
        )],
    )
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None,
    ))

    minted = sorted(n.type for n in result.nodes if n.kind == "occurrence")
    assert minted == ["Meeting", "Payment"], (
        f"each row should carry its own declared kind, got {minted}"
    )
    # The pinned fallback is not used when every row states one.
    assert "Act" not in minted
    # Both acts name the same organisation, so it stays one node.
    assert sum(1 for n in result.nodes if n.name == "Acme") == 1


def test_node_kind_entity_keeps_kind_meaning_what_it_says(db):
    """An ``about: self`` row that mints something which did not happen."""
    from app.api.modules.annotation.panel_config import Projection

    uid = _user(db, "nkind")
    iid = _infospace(db, uid, "graph-nkind")
    sid = _schema_with(db, iid, uid, OBSERVATION_CONTRACT, "nkind-schema")
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")
    _annotation(db, iid, uid, r, sid, a, {
        "document": {"observations": [{"claim": "Exhibit C"}]}
    })

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    source = AnnotationGraphSource(
        query=aq,
        projections=[Projection(
            path="document.observations[*]", about="self",
            node_kind="entity", node_type="Evidence", node_name="claim",
        )],
    )
    result = asyncio.run(collect_graph(
        db, iid, source, top_n_nodes=None, top_n_edges=None,
    ))

    ev = next(n for n in result.nodes if n.type == "Evidence")
    assert ev.kind == "entity"
    assert ev.name == "Exhibit C"


def test_a_property_row_without_its_subject_is_not_the_contracts_mistake(db, caplog):
    """``about: "<role>"`` — two different things can leave a row describing
    nobody, and only one of them is worth a line in the log.

    A row the model left without a subject is a blank in the data: one row,
    nothing to describe. A contract whose ``about`` names none of its roles is
    a mistake that every row repeats, so it is said once and not a row at a
    time — a live run used to write one warning per blank row per read.
    """
    from app.api.modules.annotation.panel_config import (
        ForwardPropertySpec, NodeRole, Projection,
    )
    from app.api.modules.graph import stream

    uid = _user(db, "prop")
    iid = _infospace(db, uid, "graph-prop")
    sid = _schema(db, iid, uid, "prop-schema")
    a = _asset(db, iid, uid, "a")
    r = _run(db, iid, uid, "r")
    _annotation(db, iid, uid, r, sid, a, {
        "document": {"profiles": [
            {"subject": {"name": "Ada", "type": "Person"}, "position": "Minister"},
            {"position": "Chair"},      # the model named nobody
        ]}
    })
    # A field with a title is labelled by it; the contract's author wrote the key.
    titled = [NodeRole(path="subject", label="Who is profiled")]

    def read(about: str):
        aq = AnnotationQuery(db, iid).scope(None).runs([r])
        source = AnnotationGraphSource(query=aq, projections=[Projection(
            path="document.profiles[*]", about=about, nodes=titled,
            properties=[ForwardPropertySpec(field="position")],
        )])
        return asyncio.run(collect_graph(
            db, iid, source, top_n_nodes=None, top_n_edges=None,
        ))

    stream._warn_about_names_no_role.cache_clear()
    with caplog.at_level("WARNING", logger=stream.__name__):
        result = read("subject")
    ada = next(n for n in result.nodes if n.name == "Ada")
    assert ada.properties.get("position") == "Minister"
    assert not caplog.records

    with caplog.at_level("WARNING", logger=stream.__name__):
        read("holder")
        read("holder")
    assert [rec.getMessage() for rec in caplog.records] == [
        "projection 'document.profiles[*]': about='holder' names none of its roles "
        "(Who is profiled); its rows describe nothing"
    ]


def test_run_schema_maps_before_any_annotation_lands(db):
    """A run's schemas are declared on the run, so its graph resolves them with
    no annotations yet. Discovering them from annotation rows alone reported a
    run with no successes as "schema declares no graphable section"."""
    from app.api.modules.annotation.panel_config import derive_projections

    uid = _user(db, "runschema")
    iid = _infospace(db, uid, "runschema")
    sid = _schema_with(db, iid, uid, {
        "type": "object",
        "properties": {"document": {"type": "object", "properties": {
            "actors": {"type": "array", "items": _entity_prop("Person")},
        }}},
    })
    r = _run(db, iid, uid, "no annotations yet")
    db.execute(text("INSERT INTO runschemalink (run_id, schema_id) VALUES (:r, :s)"), {"r": r, "s": sid})

    aq = AnnotationQuery(db, iid).scope(None).runs([r])
    assert derive_projections(AnnotationGraphSource(query=aq)._schema_map())
