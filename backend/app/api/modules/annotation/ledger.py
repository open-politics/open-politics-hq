"""The run ledger: what a run reads, and where each of those assets stands.

A run's **scope** is the assets it is meant to read — the subtrees of the
bundles it watches, plus any assets named outright. Its **annotations** say
which of them it has read, and how that went. The ledger lines the two up per
asset, so a run can be shown as a queue draining into a folder of results
without anyone fetching the results themselves.

Assets are counted at the root: CSV rows and PDF pages are annotated in their
own right, but they are parts of the asset someone put in the bundle, so their
annotations are rolled up to it (``coalesce(parent_asset_id, id)``). An asset
is *annotated* when any of its annotations succeeded, *failed* when it has
annotations and none did, and *queued* while it is in scope with none at all.
"""
from typing import Any, Literal, Optional

from sqlalchemy import func, or_, text
from sqlmodel import Session, select

from app.api.modules.annotation.models import Annotation, AnnotationRun, ResultStatus
from app.api.modules.content.models import Asset
from app.schemas import RunLedgerAsset, RunLedgerAssets, RunLedgerSummary

LedgerState = Literal["queued", "annotated"]


def run_scope(run: AnnotationRun) -> tuple[set[int], list[int]]:
    """What a run's scope is made of: the bundles whose subtrees it reads, and
    the assets it names outright.

    A run can watch one or more bundles: ``source_bundle_id`` (single, legacy),
    ``configuration["source_bundle_ids"]`` (a list — the canonical multi-bundle
    form), and ``target_bundle_id`` (one-off). An explicit ``target_asset_ids``
    list adds assets by id. The scope is the **union** of all of these — so
    adding an explicit asset to a bundle-watching run actually widens the scope
    rather than being silently shadowed by the bundle. Both empty: the run has
    no scope of its own.
    """
    cfg = run.configuration or {}
    roots: set[int] = set()
    if run.source_bundle_id:
        roots.add(run.source_bundle_id)
    roots.update(cfg.get("source_bundle_ids") or [])
    if cfg.get("target_bundle_id"):
        roots.add(cfg["target_bundle_id"])
    return roots, list(cfg.get("target_asset_ids") or [])


# Asset ids travel as one array parameter, never an IN list: psycopg binds each
# IN value as its own parameter and the protocol caps a statement at 65,535.
_NAMED = "asset.id = ANY(CAST(:scope_aids AS int[]))"
# A named row or page stands for its document.
_NAMED_ROOTS = (
    "asset.id = ANY(ARRAY(SELECT coalesce(part.parent_asset_id, part.id) FROM asset part"
    " WHERE part.id = ANY(CAST(:scope_aids AS int[]))))"
)


def run_scope_clause(session: Session, run: AnnotationRun, *, roots: bool = False):
    """SQL predicate selecting the assets in a run's scope, or None if unscoped.

    Each bundle of the scope resolves to its **subtree** (folders are bundles;
    ``bundle_ids`` is direct membership). The assets named outright are matched
    as themselves, which is what a run reads; with ``roots``, as the documents
    they belong to, which is what a run is counted in.
    """
    bundles, asset_ids = run_scope(run)
    clauses = []

    if bundles:
        from app.api.modules.content.tree import subtree_ids
        bids = list(subtree_ids(session, bundles))
        clauses.append(text("asset.bundle_ids && CAST(:scope_bids AS int[])").bindparams(scope_bids=bids))

    if asset_ids:
        clauses.append(text(_NAMED_ROOTS if roots else _NAMED).bindparams(scope_aids=asset_ids))

    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else or_(*clauses)


def in_scope_counts(session: Session, runs: list[AnnotationRun]) -> dict[int, int]:
    """How many root assets each run's scope holds — the summary's ``in_scope``
    for a whole page of runs, in one statement rather than two per run.

    The scope is spelled as rows, ``(run, bundle)`` and ``(run, asset)``; the
    recursive walk expands every run's bundles to their subtrees at once, and
    each run then counts its roots against its own bundles and the documents of
    what it names. Runs with no scope of their own are absent from the result.
    """
    scopes = {run.id: (run.infospace_id, *run_scope(run)) for run in runs}
    scopes = {rid: s for rid, s in scopes.items() if s[1] or s[2]}
    if not scopes:
        return {}

    by_bundle = [(rid, b) for rid, (_, roots, _) in scopes.items() for b in roots]
    by_asset = [(rid, a) for rid, (_, _, aids) in scopes.items() for a in aids]
    rows = session.execute(
        text("""
            WITH RECURSIVE tree(run_id, bid) AS (
                SELECT * FROM unnest(CAST(:b_runs AS int[]), CAST(:b_ids AS int[]))
                UNION
                SELECT tree.run_id, b.id FROM bundle b JOIN tree ON b.parent_bundle_id = tree.bid
            ),
            named(run_id, aid) AS (
                SELECT * FROM unnest(CAST(:a_runs AS int[]), CAST(:a_ids AS int[]))
            )
            SELECT r.run_id, (
                SELECT count(*) FROM asset
                WHERE asset.infospace_id = r.infospace_id
                  AND asset.parent_asset_id IS NULL
                  AND (
                    asset.bundle_ids && ARRAY(SELECT bid FROM tree WHERE tree.run_id = r.run_id)
                    OR asset.id = ANY(ARRAY(
                        SELECT coalesce(part.parent_asset_id, part.id)
                        FROM named JOIN asset part ON part.id = named.aid
                        WHERE named.run_id = r.run_id
                    ))
                  )
            )
            FROM unnest(CAST(:runs AS int[]), CAST(:infospaces AS int[])) AS r(run_id, infospace_id)
        """),
        {
            "b_runs": [rid for rid, _ in by_bundle], "b_ids": [b for _, b in by_bundle],
            "a_runs": [rid for rid, _ in by_asset], "a_ids": [a for _, a in by_asset],
            "runs": list(scopes), "infospaces": [s[0] for s in scopes.values()],
        },
    ).all()
    return dict(rows)


def _rollup(run: AnnotationRun):
    """Per root asset: whether any annotation succeeded, any failed, and when
    the last one landed. Served by the ``(run_id, asset_id, status)`` index."""
    root = func.coalesce(Asset.parent_asset_id, Asset.id)
    return (
        select(
            root.label("root_id"),
            func.bool_or(Annotation.status == ResultStatus.SUCCESS).label("ok"),
            func.bool_or(Annotation.status == ResultStatus.FAILED).label("bad"),
            func.max(Annotation.updated_at).label("last"),
        )
        .join(Asset, Asset.id == Annotation.asset_id)
        .where(Annotation.run_id == run.id)
        .group_by(root)
        .subquery()
    )


def _visible(package: Any) -> list:
    """What a package grant lets its reader see of the run's assets: the assets
    it names (with the ancestors of what the run annotated) and its bundles'
    subtrees. A reader with no package sees the infospace's — no clause."""
    if package is None:
        return []
    ids = list(package.asset_ids or ())
    bids = list(package.bundle_ids or ())
    clauses = []
    if ids:
        clauses.append(text("asset.id = ANY(CAST(:visible_aids AS int[]))").bindparams(visible_aids=ids))
    if bids:
        clauses.append(text("asset.bundle_ids && CAST(:visible_bids AS int[])").bindparams(visible_bids=bids))
    return [or_(*clauses)] if clauses else [Asset.id.in_([])]


def _root_filters(session: Session, run: AnnotationRun, package: Any = None) -> Optional[list]:
    """What makes an asset one of the run's roots in scope, or None if the run
    has no scope of its own (a flow step or a retry hands it assets one by one).

    A run named rows or pages outright (``target_asset_ids`` of CSV rows, PDF
    pages) reads their documents: those count as its roots."""
    scope = run_scope_clause(session, run, roots=True)
    if scope is None:
        return None
    return [scope, Asset.infospace_id == run.infospace_id, Asset.parent_asset_id.is_(None), *_visible(package)]


def summary(session: Session, run: AnnotationRun, package: Any = None) -> RunLedgerSummary:
    rolled = _rollup(run)
    annotated, failed, last = session.exec(
        select(
            func.count().filter(rolled.c.ok),
            func.count().filter(rolled.c.bad & ~rolled.c.ok),
            func.max(rolled.c.last),
        ).select_from(rolled)
    ).one()

    in_scope = queued = None
    filters = _root_filters(session, run, package)
    if filters is not None:
        roots = select(Asset.id).where(*filters).subquery()
        in_scope, queued = session.exec(
            select(func.count(), func.count().filter(rolled.c.root_id.is_(None)))
            .select_from(roots)
            .outerjoin(rolled, rolled.c.root_id == roots.c.id)
        ).one()

    per_schema = dict(session.exec(
        select(Annotation.schema_id, func.count())
        .where(Annotation.run_id == run.id)
        .group_by(Annotation.schema_id)
    ).all())

    return RunLedgerSummary(
        in_scope=in_scope,
        queued=queued or 0,
        annotated=annotated,
        failed=failed,
        annotations=sum(per_schema.values()),
        per_schema=per_schema,
        last_annotated_at=last,
    )


def assets(
    session: Session,
    run: AnnotationRun,
    state: LedgerState,
    *,
    skip: int = 0,
    limit: int = 100,
    package: Any = None,
) -> RunLedgerAssets:
    """One page of the queue (in processing order) or of the annotated
    (latest first), with the total for that state."""
    rolled = _rollup(run)

    if state == "queued":
        filters = _root_filters(session, run, package)
        if filters is None:
            return RunLedgerAssets(items=[], total=0)
        base = (
            # A queued asset's moment is when it arrived.
            select(Asset.id, Asset.title, Asset.kind, Asset.created_at, rolled.c.ok)
            .outerjoin(rolled, rolled.c.root_id == Asset.id)
            .where(*filters, rolled.c.root_id.is_(None))
        )
        order = Asset.id
    else:
        # An annotated asset's moment is when it was read.
        base = select(Asset.id, Asset.title, Asset.kind, rolled.c.last, rolled.c.ok).join(
            rolled, rolled.c.root_id == Asset.id
        ).where(*_visible(package))
        order = rolled.c.last.desc()

    total = session.exec(select(func.count()).select_from(base.subquery())).one()
    # Ties broken by id, so paging neither repeats nor skips a row.
    rows = session.exec(base.order_by(order, Asset.id.desc()).offset(skip).limit(limit)).all()
    return RunLedgerAssets(
        total=total,
        items=[
            RunLedgerAsset(
                id=id_,
                title=title,
                kind=kind,
                at=at,
                status="queued" if ok is None else "success" if ok else "failed",
            )
            for id_, title, kind, at, ok in rows
        ],
    )
