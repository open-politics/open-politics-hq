"""
Enrichment system: @enricher decorator and enricher functions.

@enricher wraps @task with enrichment defaults:
- enrichment_resolved gate (GIN-indexed, prevents re-dispatch)
- EnrichmentContext with done/fail/skip/provider
- dispatch_filter: background_content_enrichers is the default, the
  infospace's enrichment_config overrides it, the capability must be reachable

Six enrichers: ocr, geocoding, hash, language_detection, quality_score, embedding.
"""

import io
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Generator, Optional

from sqlalchemy import column, exists, literal_column, table, text, union_all, update
from sqlmodel import Session, select

from app.api.modules.content.contexts import EnrichmentContext
from app.api.modules.content.models import Asset, AssetChunk, AssetKind, ProcessingStatus
from app.api.modules.content.utils.watcher_filters import non_superseded_filter
from app.core.tasks import TaskContext, task

logger = logging.getLogger(__name__)


# ── retry_enrichment utility ──────────────────────────────────────────────────

def retry_enrichment(session: Session, asset_id: int, enricher_name: str):
    """Clear enrichment state so asset is eligible for re-enrichment."""
    session.execute(text(
        "UPDATE asset SET "
        "  enrichment_resolved = array_remove(COALESCE(enrichment_resolved, ARRAY[]::text[]), :name),"
        "  enrichment_errors = CASE WHEN jsonb_typeof(enrichment_errors) = 'object' "
        "    THEN enrichment_errors - :name ELSE enrichment_errors END "
        "WHERE id = :id"
    ), {"name": enricher_name, "id": asset_id})
    try:
        from app.core.redis import get_redis
        get_redis().delete(f"task:{enricher_name}:{asset_id}:failures")
    except Exception:
        pass


# ── @enricher decorator ───────────────────────────────────────────────────────

def enrichment_gate(enricher_name: str, capability: str | None = None):
    """Whether an enricher runs in an infospace: enabled there (or by the
    deployment's default), and its capability reachable. Also gates work that
    fills in alongside an enricher, like label vectors beside document chunks."""
    def _filter(infospace) -> bool:
        from app.api.modules.foundation_service_providers import (
            EnrichmentConfig, enricher_enabled,
        )
        from app.core.dispatch import _get_enabled_enrichers, _is_capability_configured

        config = getattr(infospace, "enrichment_config", None)
        if isinstance(config, dict):
            config = EnrichmentConfig(**config)

        if not enricher_enabled(
            enricher_name, config,
            deployment_default=enricher_name in _get_enabled_enrichers(),
        ):
            return False

        return not capability or _is_capability_configured(capability)
    return _filter


def enricher(
    name: str,
    check: Callable,
    *,
    capability: str | None = None,
    triggers: list[str] | None = None,
    **overrides,
):
    """
    The check callable takes a base query (already scoped to infospace + READY + not resolved)
    and adds enricher-specific conditions.
    """
    triggers = triggers or []
    defaults = dict(
        schedule=60,
        queue="processing",
        tags=frozenset({"enrichment"}),
    )
    defaults.update(overrides)

    def enricher_check(infospace_id: int):
        base = (
            select(Asset.id)
            .where(
                Asset.infospace_id == infospace_id,
                Asset.processing_status == ProcessingStatus.READY,
                # GIN-indexable containment negation:
                ~literal_column(f"enrichment_resolved @> ARRAY['{name}']::text[]"),
            )
        )
        # non_superseded_filter handles is_superseded + parent_is_superseded
        for clause in non_superseded_filter():
            base = base.where(clause)
        return check(base)

    class _EnrichmentContextFactory(EnrichmentContext):
        def __init__(self, **kwargs):
            kwargs["enricher_name"] = name
            # Load enrichment_config from infospace (one short session, closed before function runs)
            config = None
            try:
                from app.core.db import engine
                from app.api.modules.identity_infospace_user.models import Infospace
                with Session(engine) as s:
                    infospace = s.get(Infospace, kwargs.get("infospace_id"))
                    if infospace:
                        config = infospace.enrichment_config
                        if isinstance(config, dict):
                            from app.api.modules.foundation_service_providers import EnrichmentConfig as EC
                            config = EC(**config)
            except Exception as e:
                logger.warning("Failed to load enrichment_config: %s", e)
            kwargs["enrichment_config"] = config
            super().__init__(**kwargs)

    return task(
        name=name,
        check=enricher_check,
        context_cls=_EnrichmentContextFactory,
        capability=capability,
        dispatch_filter=enrichment_gate(name, capability),
        triggers=triggers,
        **defaults,
    )


# ── Enricher functions ────────────────────────────────────────────────────────


@enricher("ocr",
          check=lambda q: q.where(
              Asset.kind == AssetKind.PDF_PAGE,
              Asset.parent_asset_id.isnot(None),
              text("modalities @> '[\"image\"]'::jsonb"),
          ),
          capability="ocr", batch=10, queue="external_api", timeout=600,
          triggers=["asset.processed"])
def enrich_ocr(ctx: EnrichmentContext, asset_ids: list[int]):
    """OCR assets (PDF_PAGE children) with image modality."""
    from collections import defaultdict
    import asyncio
    import pymupdf

    from app.api.modules.content.utils.resolve_source_file import resolve_source_file

    # Phase 1: Load assets, group by parent
    pages_by_parent: dict[int, list[tuple[int, int | None]]] = defaultdict(list)
    blob_path_by_parent: dict[int, str] = {}

    with ctx.session() as session:
        for asset_id in asset_ids:
            asset = session.get(Asset, asset_id)
            if not asset or asset.kind != AssetKind.PDF_PAGE or not asset.parent_asset_id:
                ctx.skip(session, asset_id)
                continue
            blob_path, page_index = resolve_source_file(asset, session)
            pages_by_parent[asset.parent_asset_id].append((asset.id, page_index))
            if asset.parent_asset_id not in blob_path_by_parent:
                blob_path_by_parent[asset.parent_asset_id] = blob_path
        session.commit()

    # Let a ProviderError propagate. The @task wrapper turns it into a
    # structural block that survives until the user fixes their config, so
    # dispatch stops selecting this batch.
    ocr = ctx.provider("ocr")
    storage = ctx.provider("storage")

    # Phase 2: Load PDFs, run OCR — no DB session
    ocr_results: list[tuple[int, str | None, str, float]] = []
    ocr_failed: list[tuple[int, str]] = []

    async def _run_ocr():
        for parent_id, page_list in pages_by_parent.items():
            blob_path = blob_path_by_parent.get(parent_id)
            if not blob_path:
                for aid, _ in page_list:
                    ocr_failed.append((aid, "no blob_path for parent"))
                continue
            try:
                from app.api.modules.content.utils.storage_access import read_to_bytes
                pdf_bytes = io.BytesIO(await read_to_bytes(storage, blob_path))

                for asset_id, page_index in page_list:
                    try:
                        pdf_bytes.seek(0)
                        doc = pymupdf.open(stream=pdf_bytes.read(), filetype="pdf")
                        try:
                            page = doc.load_page(page_index or 0)
                            pix = page.get_pixmap(dpi=150)
                            image_bytes = pix.tobytes("png")
                        finally:
                            doc.close()
                        result = await ocr.extract_text(image_bytes, model=ocr.model)
                        ocr_results.append((asset_id, result.text, result.engine, result.confidence))
                    except Exception as e:
                        ocr_failed.append((asset_id, str(e)))
            except Exception as e:
                for aid, _ in page_list:
                    ocr_failed.append((aid, str(e)))

    from app.core.task_utils import run_async_in_celery
    run_async_in_celery(_run_ocr)

    # Phase 3: Write results
    with ctx.session() as session:
        for asset_id, text_content, engine, confidence in ocr_results:
            session.execute(
                update(Asset).where(Asset.id == asset_id).values(text_content=text_content)
            )
            ctx.done(session, asset_id, facets={
                "ocr_used": True, "ocr_engine": engine, "ocr_confidence": confidence,
            })
        for asset_id, reason in ocr_failed:
            ctx.fail(session, asset_id, reason)
        session.commit()

    from app.core.events import emit
    emit("asset.enriched", {"enricher_name": "ocr", "infospace_id": ctx.infospace_id})


@enricher("geocoding",
          check=lambda q: q.where(
              text("metadata->>'location' IS NOT NULL"),
              text("metadata->>'location' != ''"),
              text("metadata->>'location_lat' IS NULL"),
          ),
          capability="geocoding", batch=20, queue="external_api",
          triggers=["asset.processed"])
def enrich_geocoding(ctx: EnrichmentContext, asset_ids: list[int]):
    """Geocode assets with location facet but missing coordinates.

    Lookup chain:
    1. **Geo canon hit-first.** If the infospace has ``default_geo_canon_id``
       set, look up a CanonEntry of type ``location`` whose canonical or
       aliases match the location string AND whose ``properties.coords`` is
       populated. If hit, use those coords directly — provider call skipped.
    2. **Provider fallback.** Misses fall through to the geocoding provider.

    Provider results are NOT auto-written into the canon — population stays
    user-curated.
    """
    from app.api.modules.content.facets import get_facet
    from app.api.modules.graph.resolution import find_by_alias
    from app.api.modules.identity_infospace_user.models import Infospace

    # Phase 1: Load — collect (asset_id, location_string) pairs.
    candidates: list[tuple[int, str]] = []
    with ctx.session() as session:
        for asset_id in asset_ids:
            asset = session.get(Asset, asset_id)
            if not asset:
                continue
            facets = asset.facets or {}
            location = get_facet(facets, "location")
            if not location or not isinstance(location, str) or not location.strip():
                ctx.skip(session, asset_id)
                continue
            candidates.append((asset.id, location.strip()))
        session.commit()

    if not candidates:
        return

    # Phase 2: Canon hit-first.
    cached_writes: list[tuple[int, dict]] = []
    work: list[tuple[int, str]] = []
    with ctx.session() as session:
        infospace = session.get(Infospace, ctx.infospace_id)
        geo_canon_id = infospace.default_geo_canon_id if infospace else None

        for asset_id, location in candidates:
            cached = None
            if geo_canon_id is not None:
                ent = find_by_alias(
                    session, canon_id=geo_canon_id,
                    raw_name=location, entity_type="location",
                )
                if ent and isinstance(ent.properties, dict):
                    coords = ent.properties.get("coords")
                    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                        cached = {
                            "location_lon": float(coords[0]),
                            "location_lat": float(coords[1]),
                            "location": ent.canonical,
                        }
            if cached is not None:
                cached_writes.append((asset_id, cached))
            else:
                work.append((asset_id, location))

        for asset_id, patch in cached_writes:
            ctx.done(session, asset_id, facets=patch)
        session.commit()

    # Phase 3: Provider for misses.
    if work:
        geocoding = ctx.provider("geocoding")
        results: list[tuple[int, dict | None]] = []

        async def _geocode():
            for asset_id, location in work:
                try:
                    result = await geocoding.geocode(location)
                    results.append((asset_id, result))
                except Exception as e:
                    results.append((asset_id, None))
                    logger.warning("Geocoding failed for asset %d: %s", asset_id, e)

        from app.core.task_utils import run_async_in_celery
        run_async_in_celery(_geocode)

        with ctx.session() as session:
            for asset_id, result in results:
                if not result or "coordinates" not in result:
                    ctx.fail(session, asset_id, "no coordinates returned")
                    continue
                coords = result["coordinates"]
                if len(coords) < 2:
                    ctx.fail(session, asset_id, "invalid coordinates")
                    continue
                patch = {
                    "location_lon": float(coords[0]),
                    "location_lat": float(coords[1]),
                }
                if result.get("display_name"):
                    patch["location"] = result["display_name"]
                ctx.done(session, asset_id, facets=patch)
            session.commit()

    from app.core.events import emit
    emit("asset.enriched", {"enricher_name": "geocoding", "infospace_id": ctx.infospace_id})


@enricher("hash",
          check=lambda q: q.where(
              Asset.blob_path.isnot(None),
              Asset.content_hash.is_(None),
              Asset.parent_asset_id.is_(None),
          ),
          capability="storage", batch=50, queue="processing",
          triggers=["asset.processed"])
def enrich_hash(ctx: EnrichmentContext, asset_ids: list[int]):
    """Backfill content_hash for blob-backed roots, via the ONE derivation."""
    # Phase 1: Load
    work: list[tuple[int, str]] = []
    with ctx.session() as session:
        for asset_id in asset_ids:
            asset = session.get(Asset, asset_id)
            if not asset or not asset.blob_path or asset.content_hash:
                continue
            work.append((asset.id, asset.blob_path))

    if not work:
        return

    storage = ctx.provider("storage")

    # Phase 2: Compute hashes
    hashes: list[tuple[int, str | None]] = []

    async def _compute():
        import asyncio
        from app.api.modules.content.asset_builder import content_hash
        from app.api.modules.content.utils.storage_access import read_to_path
        for asset_id, blob_path in work:
            try:
                path, is_temp = await read_to_path(storage, blob_path)
                try:
                    # Path input → streamed in chunks; never reads the blob into RAM.
                    computed = await asyncio.to_thread(content_hash, path)
                    hashes.append((asset_id, computed))
                finally:
                    if is_temp:
                        try: path.unlink()
                        except OSError: pass
            except FileNotFoundError:
                hashes.append((asset_id, None))
            except Exception as e:
                logger.warning("Hash failed for asset %d: %s", asset_id, e)
                hashes.append((asset_id, None))

    from app.core.task_utils import run_async_in_celery
    run_async_in_celery(_compute)

    # Phase 3: Write
    with ctx.session() as session:
        for asset_id, computed in hashes:
            if computed:
                session.execute(
                    update(Asset).where(Asset.id == asset_id).values(content_hash=computed)
                )
                ctx.done(session, asset_id)
            else:
                ctx.fail(session, asset_id, "hash computation failed")
        session.commit()

    from app.core.events import emit
    emit("asset.enriched", {"enricher_name": "hash", "infospace_id": ctx.infospace_id})


@enricher("language_detection",
          check=lambda q: q.where(Asset.text_content.isnot(None)),
          batch=50, queue="processing",
          triggers=["asset.processed"])
def enrich_language(ctx: EnrichmentContext, asset_ids: list[int]):
    """Detect language for assets with text_content."""
    try:
        import langdetect
    except ImportError:
        logger.warning("langdetect not installed; skipping language detection")
        return

    with ctx.session() as session:
        assets = session.exec(select(Asset).where(Asset.id.in_(asset_ids))).all()

    results = []
    for asset in assets:
        if not asset.text_content or not asset.text_content.strip():
            results.append((asset.id, None))
            continue
        try:
            detected = langdetect.detect(asset.text_content[:5000])
            results.append((asset.id, detected))
        except Exception:
            results.append((asset.id, None))

    with ctx.session() as session:
        for asset_id, lang in results:
            if lang:
                ctx.done(session, asset_id, facets={"language": lang})
            else:
                ctx.skip(session, asset_id)
        session.commit()

    from app.core.events import emit
    emit("asset.enriched", {"enricher_name": "language_detection", "infospace_id": ctx.infospace_id})


@enricher("quality_score",
          check=lambda q: q.where(Asset.text_content.isnot(None)),
          batch=50, queue="processing",
          triggers=["asset.processed"])
def enrich_quality_score(ctx: EnrichmentContext, asset_ids: list[int]):
    """Entropy-based quality score for assets with text_content."""
    from collections import Counter
    import math

    def _entropy(text: str) -> float:
        if not text or len(text) < 10:
            return 0.0
        c = Counter(text)
        n = len(text)
        return -sum((count / n) * math.log2(count / n) for count in c.values() if count > 0)

    with ctx.session() as session:
        assets = session.exec(select(Asset).where(Asset.id.in_(asset_ids))).all()

    results = []
    for asset in assets:
        if not asset.text_content or not asset.text_content.strip():
            results.append((asset.id, None))
            continue
        score = round(_entropy(asset.text_content[:10000]), 4)
        results.append((asset.id, score))

    with ctx.session() as session:
        for asset_id, score in results:
            if score is not None:
                ctx.done(session, asset_id, facets={"quality_score": score})
            else:
                ctx.skip(session, asset_id)
        session.commit()

    from app.core.events import emit
    emit("asset.enriched", {"enricher_name": "quality_score", "infospace_id": ctx.infospace_id})


_annotation = table("annotation", column("asset_id"))


def _annotated_first(q):
    """Documents a run has read come first, then their parts, then the rest:
    they are what a reader asks about by meaning.

    Three branches, each led by its own side — the annotations, then every
    asset — so the limit stops each early. Sorting every candidate by "was
    it read" would rank all of them first: 20 s on 686k assets. An id may come
    twice where a branch ends; the batch reads it once.
    """
    q = q.where(Asset.text_content.isnot(None))
    read = select(_annotation.c.asset_id).distinct().subquery("read")
    return union_all(
        q.join(read, read.c.asset_id == Asset.id),
        q.join(read, read.c.asset_id == Asset.parent_asset_id),
        q,
    )


@enricher("embedding",
          check=_annotated_first,
          capability="embedding",
          depends_on="ocr", batch=20, queue="embedding", timeout=1800,
          max_concurrency=1, self_chain=True,
          triggers=["asset.enriched"])
def enrich_embedding(ctx: EnrichmentContext, asset_ids: list[int]):
    """Generate embeddings for assets with text_content and no chunks."""
    from app.api.modules.content.models import get_embedding_column_for_dimension

    # Phase 1: Load + Chunk
    groups: dict[int, dict] = {}  # infospace_id → group info

    with ctx.session() as session:
        from app.api.modules.embedding import chunk as chunk_mod
        from app.api.modules.embedding.embed import ensure_embedding_model
        from app.api.modules.identity_infospace_user.models import Infospace
        from app.api.modules.foundation_service_providers import get_configured_foundation_provider

        assets = session.exec(select(Asset).where(Asset.id.in_(asset_ids))).all()

        for asset in assets:
            iid = asset.infospace_id
            if iid not in groups:
                infospace = session.get(Infospace, iid)
                if not infospace:
                    continue

                sel = get_configured_foundation_provider(session, iid, "embedding")
                if not sel or not sel.model_name:
                    continue
                dim_override = infospace.get_embedding_dimension_override()

                # Resolve() reads sel from the infospace's enrichment_config
                # internally too, but we pass explicit args so the per-worker
                # cache key matches.
                provider_instance = ctx.provider(
                    "embedding", sel.provider_key, sel.model_name,
                )

                from app.core.task_utils import run_async_in_celery
                em = run_async_in_celery(
                    ensure_embedding_model,
                    session, sel.provider_key, sel.model_name,
                    dimension=dim_override,
                    infospace_id=iid,
                )
                col_name = get_embedding_column_for_dimension(em.dimension)
                if not col_name:
                    logger.error("Unsupported dimension %d for %s", em.dimension, sel.model_name)
                    continue

                groups[iid] = {
                    "provider": provider_instance,
                    "model_name": sel.model_name,
                    "em_id": em.id,
                    "col_name": col_name,
                    "dimension": em.dimension,
                    "chunk_strategy": infospace.chunk_strategy or "token",
                    "chunk_size": infospace.chunk_size or 512,
                    "chunk_overlap": infospace.chunk_overlap or 50,
                    "work": [],
                    "chunked": set(),
                }

            grp = groups.get(iid)
            if not grp:
                continue

            existing = session.exec(
                select(AssetChunk).where(AssetChunk.asset_id == asset.id)
            ).all()

            if not existing:
                if not asset.text_content:
                    continue
                existing = chunk_mod.chunk_asset(
                    session,
                    asset,
                    strategy=grp["chunk_strategy"],
                    chunk_size=grp["chunk_size"],
                    chunk_overlap=grp["chunk_overlap"],
                    overwrite_existing=False,
                )

            if existing:
                grp["chunked"].add(asset.id)
            for chunk in existing:
                has_embedding = (
                    chunk.embedding_model_id == grp["em_id"]
                    and getattr(chunk, grp["col_name"], None) is not None
                )
                if not has_embedding:
                    grp["work"].append((chunk.id, chunk.text_content or ""))

        session.commit()

    # Phase 2: Embed and store, a request at a time (no session held across
    # one). What a request returns is written before the next is sent: a batch
    # cut short by the time limit keeps what it embedded, and the next asks
    # only for the chunks still without a vector. Held in memory until the end,
    # a batch that needed more than its half hour lost all of it, and was then
    # handed the same assets again.
    from celery.exceptions import SoftTimeLimitExceeded

    from app.core.task_utils import run_async_in_celery

    EMBED_BATCH = 64  # texts per HTTP call — keeps Ollama requests under timeout

    for iid, grp in groups.items():
        work, target_dim = grp["work"], grp["dimension"]
        try:
            for start in range(0, len(work), EMBED_BATCH):
                part = work[start : start + EMBED_BATCH]
                vectors = run_async_in_celery(
                    grp["provider"].embed_texts, [text_ for _, text_ in part], grp["model_name"],
                )
                if len(vectors) != len(part):
                    raise RuntimeError("vector count mismatch")
                # Truncate for Matryoshka dimension override (native dim > target dim)
                if vectors and len(vectors[0]) > target_dim:
                    vectors = [v[:target_dim] for v in vectors]
                elif vectors and len(vectors[0]) != target_dim:
                    raise RuntimeError(f"dimension mismatch: got {len(vectors[0])}, need {target_dim}")
                with ctx.session() as session:
                    for (chunk_id, _), vector in zip(part, vectors):
                        chunk = session.get(AssetChunk, chunk_id)
                        if not chunk:
                            continue
                        setattr(chunk, grp["col_name"], vector)
                        chunk.embedding_model_id = grp["em_id"]
                        session.add(chunk)
                    session.commit()
                logger.info("Embedded batch %d–%d / %d for infospace %d",
                            start, start + len(part), len(work), iid)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error("Embedding failed for infospace %d: %s", iid, e, exc_info=True)

    # Phase 3: Mark done. An asset is done when none of its chunks waits for a
    # vector — one an earlier, cut-short batch finished included.
    with ctx.session() as session:
        for grp in groups.values():
            if not grp["chunked"]:
                continue
            vector_column = getattr(AssetChunk, grp["col_name"])
            waiting = set(session.exec(
                select(AssetChunk.asset_id)
                .where(AssetChunk.asset_id.in_(grp["chunked"]))
                .where(AssetChunk.embedding_model_id.is_distinct_from(grp["em_id"]) | vector_column.is_(None))
                .distinct()
            ).all())
            for aid in grp["chunked"] - waiting:
                ctx.done(session, aid)

        session.commit()
