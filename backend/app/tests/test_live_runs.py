"""Live runs — the streaming delta, in-place extend, and the reconciler.

Covers the load-bearing new logic without touching the LLM engine:
  * ``_delta_query`` resolves a bundle's **subtree** (the sub-bundle fix),
  * the watermark gates the delta (only ids above it),
  * the coverage anti-join skips pairs this run has already done,
  * ``extend_run`` grows a run **in place** (no child) and re-pends it,
  * ``reconcile`` hands back an orphaned RUNNING run, re-dispatches a quiet
    PENDING one (one-offs included), re-pends a live run with new content,
    and tries a FAILED one again only when someone asks,
  * ``read_with`` moves a run onto another model and keeps the one it
    replaces; the worker's cursor writes leave that change standing.
"""
from __future__ import annotations

import json as _json
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from app.api.modules.annotation.models import AnnotationRun, RunStatus
from app.api.modules.annotation.tasks.annotate import _delta_query, WATERMARK_KEY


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
    return int(db.execute(
        text(
            "INSERT INTO \"user\" (email, hashed_password, is_active, is_superuser, "
            "email_verified, full_name, created_at, updated_at) "
            "VALUES (:email, 'x', true, false, true, 'Test', now(), now()) "
            "ON CONFLICT (email) DO UPDATE SET email=EXCLUDED.email RETURNING id"
        ),
        {"email": f"live_{suffix}@t.local"},
    ).scalar())


def _infospace(db, uid: int, name: str) -> int:
    return int(db.execute(
        text(
            "INSERT INTO infospace (name, owner_id, uuid, created_at) "
            "VALUES (:n, :u, gen_random_uuid()::text, now()) RETURNING id"
        ),
        {"n": name, "u": uid},
    ).scalar())


def _schema(db, iid: int, uid: int, name: str = "s") -> int:
    return int(db.execute(
        text(
            "INSERT INTO annotationschema (name, description, output_contract, instructions, "
            "infospace_id, user_id, version, is_active, uuid, created_at, updated_at) "
            "VALUES (:n, 'd', '{}'::jsonb, 'i', :iid, :uid, '1.0', true, "
            "gen_random_uuid()::text, now(), now()) RETURNING id"
        ),
        {"n": name, "iid": iid, "uid": uid},
    ).scalar())


def _bundle(db, iid: int, uid: int, name: str, parent: int = 0) -> int:
    return int(db.execute(
        text(
            "INSERT INTO bundle (name, uuid, infospace_id, user_id, parent_bundle_id, "
            "asset_count, child_bundle_count, sealed, version, created_at, updated_at) "
            "VALUES (:n, gen_random_uuid()::text, :iid, :uid, :p, 0, 0, false, '1.0', "
            "now(), now()) RETURNING id"
        ),
        {"n": name, "iid": iid, "uid": uid, "p": parent},
    ).scalar())


def _asset(db, iid: int, uid: int, title: str, bundle_ids: list[int]) -> int:
    return int(db.execute(
        text(
            "INSERT INTO asset (title, kind, infospace_id, user_id, bundle_ids, "
            "uuid, processing_status, stub, created_at, updated_at) "
            "VALUES (:t, 'ARTICLE', :iid, :uid, CAST(:bids AS int[]), "
            "gen_random_uuid()::text, 'READY', false, now(), now()) RETURNING id"
        ),
        {"t": title, "iid": iid, "uid": uid, "bids": bundle_ids or [0]},
    ).scalar())


def _live_run(db, iid: int, uid: int, name: str, source_bundle_id: int) -> int:
    return int(db.execute(
        text(
            "INSERT INTO annotationrun (name, description, configuration, infospace_id, "
            "user_id, status, uuid, created_at, updated_at, include_parent_context, "
            "context_window, trigger_type, run_type, follow_on_version_change, live, "
            "source_bundle_id) "
            "VALUES (:n, 'd', '{}'::jsonb, :iid, :uid, 'COMPLETED', gen_random_uuid()::text, "
            "now(), now(), false, 0, 'MANUAL', 'ONE_OFF', false, true, :sb) RETURNING id"
        ),
        {"n": name, "iid": iid, "uid": uid, "sb": source_bundle_id},
    ).scalar())


def _link_schema(db, run_id: int, schema_id: int) -> None:
    db.execute(
        text("INSERT INTO runschemalink (run_id, schema_id) VALUES (:r, :s)"),
        {"r": run_id, "s": schema_id},
    )


def _annotation(db, iid, uid, run_id, schema_id, asset_id, status="SUCCESS") -> None:
    db.execute(
        text(
            "INSERT INTO annotation (run_id, schema_id, asset_id, value, status, "
            "infospace_id, user_id, timestamp, uuid, created_at, updated_at) "
            "VALUES (:r, :s, :a, '{}'::jsonb, :st, :iid, :uid, now(), "
            "gen_random_uuid()::text, now(), now())"
        ),
        {"r": run_id, "s": schema_id, "a": asset_id, "st": status, "iid": iid, "uid": uid},
    )


def _delta_ids(db, run_id: int, watermark: int = 0) -> list[int]:
    run = db.get(AnnotationRun, run_id)
    q = _delta_query(db, run, watermark)
    return [r for r in db.exec(q).all()]


def test_delta_includes_bundle_subtree(db):
    """Selecting a bundle includes its sub-bundles — the case the legacy
    ``bundle_ids @> ARRAY[bid]`` containment query missed."""
    uid = _user(db, "subtree")
    iid = _infospace(db, uid, "subtree")
    sid = _schema(db, iid, uid)
    parent_b = _bundle(db, iid, uid, "parent")
    child_b = _bundle(db, iid, uid, "child", parent=parent_b)

    a_top = _asset(db, iid, uid, "top", [parent_b])
    a_sub = _asset(db, iid, uid, "sub", [child_b])   # only in the sub-bundle
    _asset(db, iid, uid, "elsewhere", [9999])        # unrelated bundle

    run_id = _live_run(db, iid, uid, "watcher", source_bundle_id=parent_b)
    _link_schema(db, run_id, sid)

    ids = _delta_ids(db, run_id)
    assert set(ids) == {a_top, a_sub}, "delta must span the whole subtree"


def test_watermark_bounds_the_delta(db):
    """The watermark is the cursor — the delta returns only assets above it,
    ordered by id, so batches advance monotonically. (Dedup of already-done
    pairs is the engine's pair-level skip, not this query.)"""
    uid = _user(db, "wm")
    iid = _infospace(db, uid, "wm")
    sid = _schema(db, iid, uid)
    b = _bundle(db, iid, uid, "b")
    a1 = _asset(db, iid, uid, "a1", [b])
    a2 = _asset(db, iid, uid, "a2", [b])
    run_id = _live_run(db, iid, uid, "watcher", source_bundle_id=b)
    _link_schema(db, run_id, sid)

    # From the start (watermark 0) the whole scope is in the delta, ordered by id.
    assert _delta_ids(db, run_id) == [a1, a2]

    # Watermark at a1 → only a2 (new content above the line).
    assert _delta_ids(db, run_id, watermark=a1) == [a2]

    # Watermark at the last id → caught up.
    assert _delta_ids(db, run_id, watermark=a2) == []


def test_scope_unions_bundle_and_explicit_assets(db):
    """An explicit asset added to a bundle-watching run widens the scope (union),
    rather than being shadowed by the bundle."""
    uid = _user(db, "union")
    iid = _infospace(db, uid, "union")
    sid = _schema(db, iid, uid)
    b = _bundle(db, iid, uid, "b")
    in_bundle = _asset(db, iid, uid, "in_bundle", [b])
    outside = _asset(db, iid, uid, "outside", [9999])  # not in the watched bundle

    run = AnnotationRun(
        name="u", infospace_id=iid, user_id=uid, status=RunStatus.COMPLETED,
        live=True, source_bundle_id=b,
        configuration={"target_asset_ids": [outside]},
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    _link_schema(db, run.id, sid)
    db.commit()

    assert set(_delta_ids(db, run.id)) == {in_bundle, outside}


def test_delta_unions_multiple_bundles(db):
    """A live run can watch several bundles at once (configuration.source_bundle_ids);
    the delta spans the union of their subtrees."""
    uid = _user(db, "multi")
    iid = _infospace(db, uid, "multi")
    sid = _schema(db, iid, uid)
    b1 = _bundle(db, iid, uid, "b1")
    b2 = _bundle(db, iid, uid, "b2")
    b2_child = _bundle(db, iid, uid, "b2child", parent=b2)
    a1 = _asset(db, iid, uid, "a1", [b1])
    a2 = _asset(db, iid, uid, "a2", [b2])
    a2_sub = _asset(db, iid, uid, "a2sub", [b2_child])   # sub-bundle of a watched bundle
    _asset(db, iid, uid, "elsewhere", [9999])

    run = AnnotationRun(
        name="multi", infospace_id=iid, user_id=uid, status=RunStatus.COMPLETED,
        live=True, configuration={"source_bundle_ids": [b1, b2]},
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    _link_schema(db, run.id, sid)
    db.commit()

    ids = _delta_ids(db, run.id)
    assert set(ids) == {a1, a2, a2_sub}, "delta must union both bundles' subtrees"


def test_extend_run_grows_in_place(db):
    """extend_run appends scope to the SAME run and re-pends it — no child row."""
    from app.api.modules.annotation.services.annotation_service import AnnotationService

    uid = _user(db, "extend")
    iid = _infospace(db, uid, "extend")
    sid = _schema(db, iid, uid)
    a1 = _asset(db, iid, uid, "a1", [0])
    a2 = _asset(db, iid, uid, "a2", [0])

    # A plain completed run over an explicit list, watermark already advanced.
    run = AnnotationRun(
        name="r", infospace_id=iid, user_id=uid, status=RunStatus.COMPLETED,
        configuration={"target_asset_ids": [a1], WATERMARK_KEY: a1},
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id

    runs_before = db.exec(text("SELECT count(*) FROM annotationrun")).scalar()

    svc = AnnotationService(session=db)
    # emit() is fire-and-forget; tolerate no broker in the test env.
    try:
        returned = svc.extend_run(
            run_id=run_id, user_id=uid, infospace_id=iid,
            asset_ids=[a2], schema_ids=[sid],
        )
    except Exception:
        returned = db.get(AnnotationRun, run_id)

    runs_after = db.exec(text("SELECT count(*) FROM annotationrun")).scalar()
    assert runs_after == runs_before, "extend must not create a new run"

    refreshed = db.get(AnnotationRun, run_id)
    assert returned.id == run_id
    assert refreshed.status == RunStatus.PENDING
    assert a2 in (refreshed.configuration or {}).get("target_asset_ids", [])
    assert WATERMARK_KEY not in (refreshed.configuration or {}), "watermark reset on extend"
    assert sid in [s.id for s in refreshed.target_schemas]


# ─── reconcile ───────────────────────────────────────────────────────────────


def _run_in(db, iid: int, uid: int, status: RunStatus, *, quiet_minutes: int = 0,
            live: bool = False, source_bundle_id=None) -> AnnotationRun:
    from datetime import datetime, timedelta, timezone

    run = AnnotationRun(
        name=f"r-{status.value}", infospace_id=iid, user_id=uid, status=status,
        live=live, source_bundle_id=source_bundle_id,
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=quiet_minutes),
    )
    db.add(run)
    db.flush()
    return run


def test_reconcile_hands_back_a_running_run_no_worker_holds(db):
    """A worker died mid-batch: its lease lapsed, the status still says RUNNING."""
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "rec_running")
    iid = _infospace(db, uid, "rec_running")
    run = _run_in(db, iid, uid, RunStatus.RUNNING)

    assert reconcile(db, run, held=True) is None, "a held run is a worker's — leave it"
    assert run.status == RunStatus.RUNNING
    assert reconcile(db, run, held=False) == "reclaimed"
    assert run.status == RunStatus.PENDING


def test_reconcile_dispatches_a_quiet_pending_run_one_offs_included(db):
    """The regression: only live runs were ever re-dispatched, so a one-off
    whose chain died sat "waiting for a worker" until something else ran."""
    from app.api.modules.annotation.tasks.reconcile import QUIET_AFTER, reconcile

    uid = _user(db, "rec_pending")
    iid = _infospace(db, uid, "rec_pending")
    fresh = _run_in(db, iid, uid, RunStatus.PENDING)
    quiet = _run_in(db, iid, uid, RunStatus.PENDING,
                    quiet_minutes=int(QUIET_AFTER.total_seconds() // 60) + 1)

    assert reconcile(db, fresh, held=False) is None, "just queued — give it a moment"
    assert reconcile(db, fresh, held=False, force=True) == "dispatched", "asked: no waiting"
    assert reconcile(db, quiet, held=False) == "dispatched"
    assert not quiet.live


def test_reconcile_repends_a_live_run_only_for_new_content(db):
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "rec_live")
    iid = _infospace(db, uid, "rec_live")
    bundle = _bundle(db, iid, uid, "watched")
    first = _asset(db, iid, uid, "first", [bundle])
    run = _run_in(db, iid, uid, RunStatus.COMPLETED, live=True, source_bundle_id=bundle)
    # Caught up means read: the asset under the watermark has its annotation.
    _annotation(db, iid, uid, run.id, _schema(db, iid, uid), first)
    run.configuration = {WATERMARK_KEY: first}

    assert reconcile(db, run, held=False) is None, "caught up — nothing above the watermark"
    _asset(db, iid, uid, "second", [bundle])
    assert reconcile(db, run, held=False) == "repended"
    assert run.status == RunStatus.PENDING and run.progress_total is None


def test_reconcile_leaves_a_finished_one_off_alone(db):
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "rec_done")
    iid = _infospace(db, uid, "rec_done")
    run = _run_in(db, iid, uid, RunStatus.COMPLETED)
    assert reconcile(db, run, held=False, force=True) is None
    assert run.status == RunStatus.COMPLETED


def test_an_asset_that_joins_behind_the_watermark_is_swept(db):
    """The watermark only moves forward: an older asset moved into a watched
    bundle is below it from the start. The reconciler sees the scope move and
    something unread behind the watermark; the sweep reads it; a pass that
    finished remembers the scope, so nothing is re-pended for it again."""
    from app.api.modules.annotation.tasks.annotate import (
        SCOPE_SIG_KEY, _finish_pass, _stragglers_query,
    )
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "sweep")
    iid = _infospace(db, uid, "sweep")
    schema = _schema(db, iid, uid)
    watched = _bundle(db, iid, uid, "watched")
    elsewhere = _bundle(db, iid, uid, "elsewhere")
    old = _asset(db, iid, uid, "old", [elsewhere])          # the lower id
    read = _asset(db, iid, uid, "read", [watched])
    run = _run_in(db, iid, uid, RunStatus.COMPLETED, live=True, source_bundle_id=watched)
    _annotation(db, iid, uid, run.id, schema, read)
    run.configuration = {WATERMARK_KEY: read}
    _finish_pass(db, run)
    assert reconcile(db, run, held=False) is None, "read, and the scope as the pass left it"

    # The old asset is moved in — the way the tree moves it, raw SQL, no row touched otherwise.
    db.execute(text("UPDATE asset SET bundle_ids = ARRAY[:b]::int[] WHERE id = :a"), {"b": watched, "a": old})
    assert old < read
    assert [r for r in db.exec(_stragglers_query(db, run, 0, read)).all()] == [old]
    assert reconcile(db, run, held=False) == "repended"

    # Read now (what the sweep's batch leaves): nothing behind the watermark,
    # and once the pass finishes the moved scope is the remembered one.
    _annotation(db, iid, uid, run.id, schema, old)
    assert [r for r in db.exec(_stragglers_query(db, run, 0, read)).all()] == []
    run.status = RunStatus.COMPLETED
    _finish_pass(db, run)
    assert run.configuration[SCOPE_SIG_KEY] == [2, old + read]
    assert reconcile(db, run, held=False) is None


def test_an_asset_that_yields_nothing_is_swept_once_per_change_of_scope(db):
    from app.api.modules.annotation.tasks.annotate import _finish_pass
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "sweep_once")
    iid = _infospace(db, uid, "sweep_once")
    watched = _bundle(db, iid, uid, "watched")
    empty = _asset(db, iid, uid, "empty csv", [watched])    # read, but nothing came of it
    run = _run_in(db, iid, uid, RunStatus.COMPLETED, live=True, source_bundle_id=watched)
    run.configuration = {WATERMARK_KEY: empty}
    # A pass that swept it and finished: the scope is remembered as is.
    _finish_pass(db, run)
    assert reconcile(db, run, held=False) is None, "unread, but the scope has not moved since"


def test_reconcile_tries_a_failed_run_again_only_when_asked(db):
    """A failure stays said until a person has dealt with its cause — the
    heartbeat never retries it; Continue, and a change of model, do."""
    from app.api.modules.annotation.tasks.reconcile import reconcile

    uid = _user(db, "rec_failed")
    iid = _infospace(db, uid, "rec_failed")
    run = _run_in(db, iid, uid, RunStatus.FAILED, quiet_minutes=30, live=True)
    run.error_message = "Provider initialization failed"

    assert reconcile(db, run, held=False) is None
    assert reconcile(db, run, held=False, force=True) == "restarted"
    assert run.status == RunStatus.PENDING and run.error_message is None


# ─── The model a run reads with ──────────────────────────────────────────────


@pytest.fixture
def resolved(monkeypatch):
    """Every pin resolves; what ``resolve`` was asked is kept."""
    import app.api.modules.foundation_service_providers as fsp

    calls = []
    monkeypatch.setattr(fsp, "resolve", lambda *a, **kw: calls.append((a, kw)))
    return calls


def _pinned_run(db, suffix: str, config: dict) -> AnnotationRun:
    uid = _user(db, suffix)
    run = _run_in(db, _infospace(db, uid, suffix), uid, RunStatus.COMPLETED_WITH_ERRORS, live=True)
    run.configuration = config
    db.flush()
    return run


def test_read_with_keeps_the_model_it_replaces(db, resolved):
    """The endpoint serves another model now: the run moves onto it, and what
    read its earlier annotations stays said."""
    from app.api.modules.annotation.plan import pinned, read_with

    # Pinned under the keys older runs were saved with, holding a key of its own.
    run = _pinned_run(db, "model_change", {
        "ai_provider": "llamacpp", "ai_model": "old.gguf", WATERMARK_KEY: 7, "api_keys": {"llamacpp": "k"},
    })

    assert read_with(db, run, "llamacpp", "new.gguf", user_id=run.user_id) is True
    assert run.configuration == {
        "provider": "llamacpp", "model": "new.gguf", WATERMARK_KEY: 7, "api_keys": {"llamacpp": "k"},
    }, "one pin, under one spelling — the cursor and the keys are not the model's to move"
    (args, kw), = resolved
    assert args == ("language", "llamacpp", "new.gguf") and kw["runtime_key"] == "k", \
        "resolved before it is written, on the run's own key"
    (reading,) = run.trail
    assert (reading["provider"], reading["model"], reading["by"]) == ("llamacpp", "old.gguf", run.user_id)
    assert reading["until"]

    assert read_with(db, run, "llamacpp", "new.gguf", user_id=run.user_id) is False, "the same pin is no change"
    assert len(run.trail) == 1

    # Unpinned, it follows the saved selection again.
    assert read_with(db, run, None, None, user_id=run.user_id) is True
    assert pinned(run.configuration) == (None, None)
    assert [r["model"] for r in run.trail] == ["old.gguf", "new.gguf"]


def test_read_with_refuses_a_pin_that_does_not_resolve(db, monkeypatch):
    """Checked before anything is written: a run is never left pinned to an
    endpoint that does not resolve."""
    import app.api.modules.foundation_service_providers as fsp
    from app.api.modules.annotation.plan import pinned, read_with
    from app.api.modules.foundation_service_providers import ProviderError

    def refuse(*a, **kw):
        raise ProviderError("Unknown language provider: nowhere")

    monkeypatch.setattr(fsp, "resolve", refuse)
    run = _pinned_run(db, "model_refused", {"provider": "llamacpp", "model": "old.gguf"})

    with pytest.raises(ProviderError):
        read_with(db, run, "nowhere", "m", user_id=run.user_id)
    assert pinned(run.configuration) == ("llamacpp", "old.gguf") and run.trail == []


def test_a_trial_reads_with_its_runs_model_wherever_that_has_moved(db, resolved):
    """A trial copied its run's configuration when it was opened; the pin in
    that copy is not what it reads with."""
    from app.api.modules.annotation.plan import language_for, read_with

    run = _pinned_run(db, "model_trial", {"provider": "llamacpp", "model": "old.gguf"})
    trial = AnnotationRun(name="trial", infospace_id=run.infospace_id, user_id=run.user_id,
                          trial_of=run.id, configuration=dict(run.configuration))
    db.add(trial)
    db.flush()

    read_with(db, run, "llamacpp", "new.gguf", user_id=run.user_id)
    resolved.clear()
    language_for(db, trial)
    (args, _), = resolved
    assert args == ("language", "llamacpp", "new.gguf")


def test_a_cursor_write_keeps_what_changed_on_the_run_meanwhile(db):
    """A worker holds the run as it loaded it when the batch began. Writing a
    cursor back from that copy undid whatever was changed during the batch."""
    from app.api.modules.annotation.tasks.annotate import SCOPE_SIG_KEY, _finish_pass

    uid = _user(db, "cursor_merge")
    iid = _infospace(db, uid, "cursor_merge")
    watched = _bundle(db, iid, uid, "watched")
    run = _run_in(db, iid, uid, RunStatus.RUNNING, live=True, source_bundle_id=watched)
    run.configuration = {"model": "old.gguf", WATERMARK_KEY: 1}
    db.flush()

    # Changed behind the worker's back: its copy still says the old model.
    db.execute(
        text("UPDATE annotationrun SET configuration = CAST(:c AS json) WHERE id = :id"),
        {"c": _json.dumps({"model": "new.gguf", WATERMARK_KEY: 1}), "id": run.id},
    )
    assert run.configuration["model"] == "old.gguf"

    _finish_pass(db, run)
    assert run.configuration["model"] == "new.gguf" and SCOPE_SIG_KEY in run.configuration


def test_a_runs_configuration_is_locked_without_waiting_on_its_annotations(infospace_factory, user_id):
    """Every annotation being written holds KEY SHARE on its run, through the
    foreign key. The configuration is locked the way its own write locks it,
    which waits for none of them — FOR UPDATE would, and a change of model
    would hang behind a batch."""
    from sqlalchemy.exc import OperationalError

    from app.api.modules.annotation.plan import locked
    from app.core.db import engine

    iid = infospace_factory(f"Run lock {uuid.uuid4().hex[:6]}", user_id)
    with Session(engine) as s:
        run = AnnotationRun(name="busy", infospace_id=iid, user_id=user_id, configuration={"model": "m"})
        s.add(run)
        s.commit()
        mine = {"id": run.id}

    with engine.connect() as writing, engine.connect() as other, Session(engine) as s:
        writing.execute(text("SELECT 1 FROM annotationrun WHERE id = :id FOR KEY SHARE"), mine)
        s.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert locked(s, s.get(AnnotationRun, mine["id"])) == {"model": "m"}
        with pytest.raises(OperationalError):  # and it is a lock: the next writer waits
            other.execute(text("SELECT 1 FROM annotationrun WHERE id = :id FOR NO KEY UPDATE NOWAIT"), mine)


def test_changing_the_model_gets_a_failed_run_moving(client, headers, infospace_factory, user_id, monkeypatch):
    """``PUT /runs/{id}/model``, the way a run stuck on a model its endpoint no
    longer serves is reached: the pin moves, what it replaces is on the trail,
    and the run is back in the queue."""
    import app.api.modules.foundation_service_providers as fsp
    import app.core.events as events
    from app.core.config import settings
    from app.core.db import engine

    asked = []
    monkeypatch.setattr(events, "emit", lambda name, payload: asked.append(name))
    iid = infospace_factory(f"Run model {uuid.uuid4().hex[:6]}", user_id)
    with Session(engine) as s:
        run = AnnotationRun(
            name="stuck", infospace_id=iid, user_id=user_id, status=RunStatus.FAILED, live=True,
            error_message="Provider initialization failed",
            configuration={"provider": "llamacpp", "model": "old.gguf"},
        )
        s.add(run)
        s.commit()
        url = f"{settings.API_V1_STR}/infospaces/{iid}/runs/{run.id}/model"

    assert client.put(url, headers=headers, json={"model": "m"}).status_code == 422, "a model names its endpoint"
    refused = client.put(url, headers=headers, json={"provider": "nowhere", "model": "m"})
    assert refused.status_code == 400 and "nowhere" in refused.json()["detail"]
    assert asked == []

    monkeypatch.setattr(fsp, "resolve", lambda *a, **kw: None)
    r = client.put(url, headers=headers, json={"provider": "llamacpp", "model": "new.gguf"})
    assert r.status_code == 200, r.text
    moved = r.json()
    assert moved["verdict"] == "restarted" and asked == ["annotation_run.created"]
    assert moved["run"]["status"] == "pending" and moved["run"]["error_message"] is None
    assert moved["run"]["configuration"] == {"provider": "llamacpp", "model": "new.gguf"}
    (reading,) = moved["run"]["trail"]
    assert (reading["provider"], reading["model"], reading["by"]) == ("llamacpp", "old.gguf", user_id)
