"""The embedding enricher keeps what it has embedded.

A batch is twenty assets, and on a CPU the chunks of twenty long documents do
not fit in its half hour. It used to hold every vector in memory until the last
request returned, so the time limit threw the whole half hour away and the next
batch was handed the same assets.
"""
from __future__ import annotations

import types
from contextlib import contextmanager

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import text

from app.api.modules.content import enrichers
from app.tests.test_live_runs import (  # noqa: F401 — fixtures
    _asset,
    _infospace,
    _user,
    db,
    pg_engine,
)

DIM = 384
CHUNKS = 70          # one request carries 64


class _Ctx:
    """The enricher's context, on the test's own session."""

    def __init__(self, db, provider):
        self._db, self._provider, self.done_ids = db, provider, []

    @contextmanager
    def session(self):
        yield self._db

    def provider(self, *_a, **_k):
        return self._provider

    def done(self, _session, asset_id, facets=None):
        self.done_ids.append(asset_id)


class _Provider:
    def __init__(self, cut_after: int | None = None):
        self.asked: list[int] = []
        self._cut_after = cut_after

    async def embed_texts(self, texts, _model):
        if self._cut_after is not None and len(self.asked) >= self._cut_after:
            raise SoftTimeLimitExceeded()
        self.asked.append(len(texts))
        return [[0.0] * DIM for _ in texts]


@pytest.fixture
def world(db, monkeypatch):
    uid = _user(db, "embed")
    iid = _infospace(db, uid, "embed")
    asset = _asset(db, iid, uid, "long", [])
    db.execute(text("UPDATE asset SET text_content = 'x' WHERE id = :a"), {"a": asset})
    em = int(db.execute(text(
        "INSERT INTO embeddingmodel (name, provider, dimension, is_active, created_at) "
        "VALUES ('test-embed', 'test', :d, true, now()) RETURNING id"), {"d": DIM}).scalar())
    db.execute(text(
        "INSERT INTO assetchunk (asset_id, chunk_index, text_content, chunk_metadata, created_at) "
        "SELECT :a, g, 'chunk ' || g, '{}', now() FROM generate_series(1, :n) g"),
        {"a": asset, "n": CHUNKS})
    db.flush()

    async def _model(*_a, **_k):
        return types.SimpleNamespace(id=em, dimension=DIM)

    monkeypatch.setattr("app.api.modules.embedding.embed.ensure_embedding_model", _model)
    monkeypatch.setattr(
        "app.api.modules.foundation_service_providers.get_configured_foundation_provider",
        lambda *_a, **_k: types.SimpleNamespace(provider_key="test", model_name="test-embed"),
    )
    return types.SimpleNamespace(db=db, asset=asset)


def _embedded(db, asset: int) -> int:
    return int(db.execute(text(
        "SELECT count(*) FROM assetchunk WHERE asset_id = :a AND embedding_384 IS NOT NULL"),
        {"a": asset}).scalar())


def test_a_batch_cut_short_keeps_what_it_embedded(world):
    cut = _Provider(cut_after=1)
    first = _Ctx(world.db, cut)
    with pytest.raises(SoftTimeLimitExceeded):
        enrichers.enrich_embedding(first, [world.asset])
    assert _embedded(world.db, world.asset) == 64
    assert first.done_ids == []

    rest = _Provider()
    second = _Ctx(world.db, rest)
    enrichers.enrich_embedding(second, [world.asset])
    assert rest.asked == [CHUNKS - 64]          # only what was still without a vector
    assert _embedded(world.db, world.asset) == CHUNKS
    assert second.done_ids == [world.asset]


def test_an_asset_whose_vectors_are_all_there_is_done(world):
    whole = _Provider()
    enrichers.enrich_embedding(_Ctx(world.db, whole), [world.asset])
    assert whole.asked == [64, CHUNKS - 64]

    again = _Provider()
    ctx = _Ctx(world.db, again)
    enrichers.enrich_embedding(ctx, [world.asset])
    assert again.asked == [] and ctx.done_ids == [world.asset]
