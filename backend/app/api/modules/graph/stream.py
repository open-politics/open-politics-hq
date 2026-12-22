"""Unified chunked graph streaming.

One streaming engine. Two data-source variants:
  - ``AnnotationGraphSource``   — ephemeral, scans annotation triplet arrays
  - ``PersistentGraphSource``   — materialized, reads the ``GraphEdge`` table

Both yield ``GraphChunk(nodes, edges)`` progressively. Callers cap the stream
via ``top_n_nodes`` / ``top_n_edges`` so the full graph never has to load
into Python.

Used by:
  - ``AnnotationQuery.graph()`` — delegates to ``stream_graph(AnnotationGraphSource(...))``
  - Future persistent-graph routes — ``stream_graph(PersistentGraphSource(...))``

Collection is a drain: ``collect_graph`` assembles a ``GraphResult`` from the
chunk iterator (bounded by the same caps).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import logging
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Iterator, Literal, Protocol, runtime_checkable

from sqlalchemy import text
from sqlmodel import Session

from app.api.modules.annotation.panel_config import (
    ForwardPropertySpec,
    NodeRole,
    Projection,
)
from app.api.modules.annotation.schema_map import (
    OBJECT_NAME_KEYS,
    PREDICATE_KEYS,
    SUBJECT_NAME_KEYS,
)
from app.api.modules.graph.places import name_key, resolve_places
from app.api.modules.graph.schemas import (
    GraphChunkData as GraphChunk,
    GraphEdgeData as GraphEdge,
    GraphNodeData as GraphNode,
    GraphResultData as GraphResult,
    NodePlace,
)
from app.core.db import tolerated
from app.core.filters import (
    jsonb_accessor, jsonb_value_accessor, parse_explosion, safe_array_elements,
    scalar_of,
)

logger = logging.getLogger(__name__)


# ─── What a row says ────────────────────────────────────────────────────────


_ISO_LEAD = re.compile(r"^\s*\d{4}[-/.]\d")


def _as_ts(v: Any) -> str | None:
    """A timestamp string we're willing to compare, or None.

    Gate mirrors ``AnnotationQuery._safe_timestamptz_sql``: a leading 4-digit
    year plus a separator. Extracted date fields are free text, so prose and
    ``<UNKNOWN>`` sentinels have to fall out rather than poison a min/max.
    Comparison is lexicographic, which is chronological for ISO-8601 — the
    format structured date extraction emits.
    """
    if not isinstance(v, str):
        return None
    s = v.strip()
    return s if s and _ISO_LEAD.match(s) else None


Span = tuple[str | None, str | None, bool]
"""``(lo, hi, open)`` over ISO strings. Open means "from ``lo`` onward" — the
*only a timestamp* case — and is why an emitted end can be ``None``."""


def _span(lo: Any, hi: Any) -> Span | None:
    """The interval one row states, if it states one. ``start`` + ``end`` is
    closed; a bare ``at`` says when something began, not how long it lasted."""
    a, b = _as_ts(lo), _as_ts(hi)
    if a is None and b is None:
        return None
    return a, b, b is None


def _widen(span: Span | None, other: Span | None) -> Span | None:
    """The union of two spans. An open end is absorbing: "from A onward" joined
    with ``[B, C]`` is "from min(A, B) onward"."""
    if span is None or other is None:
        return span or other
    lo, hi, is_open = span
    a, b, b_open = other
    if a is not None and (lo is None or a < lo):
        lo = a
    if b is not None and (hi is None or b > hi):
        hi = b
    return lo, hi, is_open or b_open


def _ends(span: Span | None) -> tuple[str | None, str | None]:
    """A span as the ``(t0, t1)`` the wire carries."""
    if span is None:
        return None, None
    lo, hi, is_open = span
    return lo, None if is_open else hi


class Facts:
    """What one row says about the thing it describes — when it holds, where it
    is, how much, on what grounds, how it reads.

    Read **once per row** and shared by every atom the row fans into, so each
    slot they touch absorbs the same facts. Its arguments are a projection's
    bindings, under the names a projection gives them.
    """

    __slots__ = (
        "span", "activity", "places", "magnitude", "evidence", "evidence_key",
        "label", "occurrence", "properties", "edge_group", "group",
    )

    def __init__(
        self,
        *,
        t0: Any = None,
        t1: Any = None,
        act0: Any = None,
        act1: Any = None,
        place: Any = None,
        place_to: Any = None,
        place_kind: Any = None,
        place_source: str = "row",
        magnitude: float | None = None,
        evidence: dict[str, Any] | None = None,
        label: str | None = None,
        occurrence: bool = False,
        properties: Mapping[str, Any] | None = None,
        edge_group: Any = None,
        group: Any = None,
        interned: dict[tuple, NodePlace] | None = None,
    ) -> None:
        self.span = _span(t0, t1)
        self.activity = _span(act0, act1)
        # ── Places accumulate; they do not overwrite ────────────────────────
        #
        # A node's location is a *list*, because that is what the world is: a
        # company holds a registered office, a head office and a tax residence
        # at the same time, in three countries, each over its own interval.
        # First-seen-wins gives one right answer and several wrong ones, and
        # makes a redomiciliation invisible.
        #
        # A place with both ends is a trajectory — the row is at neither, it
        # spans them, and the renderer needs both to draw the arc.
        #
        # ``place_source`` is the rung of the place ladder the row speaks from:
        # a stated site ("the meeting was in Valletta") outranks a seat ("the
        # company is registered there"), and both must stay distinguishable
        # downstream.
        stated: list[tuple[tuple, NodePlace]] = []
        if place or place_to:
            lo, hi = (self.span[0], self.span[1]) if self.span else (None, None)
            kind = str(place_kind) if place_kind else None
            for raw, end in ((place, "from" if place_to else None), (place_to, "to")):
                if not raw:
                    continue
                key = (str(raw), lo, hi, kind, place_source, end)
                claim = interned.get(key) if interned is not None else None
                if claim is None:
                    # One object per distinct claim, shared by every node that
                    # carries it — a NodePlace is frozen, so sharing is safe.
                    claim = NodePlace(**{
                        "place": key[0], "from": lo, "to": hi,
                        "kind": kind, "source": place_source, "end": end,
                    })
                    if interned is not None:
                        interned[key] = claim
                stated.append((key, claim))
        self.places = tuple(stated)
        # Magnitude is what the document said this act was worth. Kept apart
        # from ``frequency`` (how often we saw it) because they answer
        # different questions and conflating them is how "mentioned a lot"
        # starts looking like "large".
        self.magnitude = magnitude
        if isinstance(evidence, dict) and evidence:
            self.evidence = evidence
            # What two rows citing the same grounds have in common.
            try:
                self.evidence_key: Any = json.dumps(evidence, sort_keys=True, default=str)
            except (TypeError, ValueError):
                self.evidence_key = id(evidence)
        else:
            self.evidence = self.evidence_key = None
        self.label = label or None
        self.occurrence = bool(occurrence)
        # The row's forwarded fields, in the order it declares them.
        self.properties = tuple(
            (name, value) for name, value in properties.items() if value is not None
        ) if properties else ()
        self.edge_group = edge_group
        self.group = group

    def for_edges(self) -> Facts:
        """What the role edges of an ``about: self`` row carry of it.

        **Participants inherit nothing** — handing every atom the same facts
        is what smeared one row's date across everyone named in it, so a
        person's interval became the union of every act they ever appeared in.

        With one exception, and it is not a leak: the row's group and its
        forwarded fields describe the ROW — ``modality``, ``kind``,
        ``currency`` — and every role edge of one row belongs to that row. An
        edge out of a ``denied`` statement is a denied edge; withholding that
        is how a denial paints exactly like an assertion. The distinction is
        whose fact it is, not where it is convenient to put it.
        """
        if self.edge_group is None and not self.properties:
            return _NOTHING
        out = Facts()
        out.edge_group, out.properties = self.edge_group, self.properties
        return out


_NOTHING = Facts()


# ─── Row shape ──────────────────────────────────────────────────────────────


@dataclass(slots=True)
class TripletRow:
    """One edge atom as seen by a source's window iterator.

    Sources normalize their rows into this shape; ``stream_graph`` accumulates
    them without caring which backend produced them.

    ``facts`` is what the row says about the relationship — its interval, its
    grounds, its magnitude, its forwarded fields and group (:class:`Facts`).
    Every atom of one row shares one.

    ``source_path`` records which projection produced the atom, so panels can
    split or unify by field the way ``GraphEdge.source_field_path`` already
    allows for curated edges.
    """

    annotation_id: int
    subject_name: str
    subject_type: str
    predicate: str
    object_name: str
    object_type: str
    weight: int = 1
    facts: Facts = _NOTHING
    source_path: str | None = None
    subject_role: str | None = None
    object_role: str | None = None


@dataclass(slots=True)
class NodeRow:
    """One node atom — an entity mention that carries no relationship.

    A single-role projection (an entity roster, a lone ``participants[*]``)
    produces these. Without them such entities would be invisible: node objects
    used to be materialized *only* from edge slots, so an entity nobody related
    to anything simply never appeared, however often it was named.
    """

    annotation_id: int
    name: str
    type: str
    facts: Facts = _NOTHING
    source_path: str | None = None
    role: str | None = None


#: What a source's ``windows()`` yields. Edge atoms and node atoms interleave
#: freely — one projection can produce both.
GraphAtom = TripletRow | NodeRow


# ─── GraphSource protocol ───────────────────────────────────────────────────


@runtime_checkable
class GraphSource(Protocol):
    """Iterator shape that ``stream_graph`` consumes."""

    def windows(self, size: int | None) -> Iterator[tuple[int, int | None, list[GraphAtom]]]:
        """Read the source a window at a time, of at most *size* of its rows:
        how many went into each, how many are still to come — None where it
        cannot say — and their atoms."""
        ...


# ─── AnnotationGraphSource (ephemeral) ──────────────────────────────────────


@dataclass
class AnnotationGraphSource:
    """Ephemeral source: scans ``annotation.value`` through N **projections**.

    A projection declares an array to explode plus how to read node identity,
    time, place, weight and evidence off each row. That makes a triplet array,
    a nested observation row, and a bare entity roster three instances of one
    thing — and because node identity is a global hash of name+type, an entity
    named in a nested row and the same entity named in a triplet **collapse
    into one node** with no reconciliation code.

    Keeps the ``AnnotationQuery`` so scope, filters, merge-maps, and run/schema
    selection flow through a single codepath.

    Panel-wide extensions (all default to "off"):

    - ``edge_weight_mode``: how ``Projection.weight`` values aggregate into
      ``computed_weight`` within ``stream_graph``.
    - ``edge_group_by``: adds a column to the per-edge aggregation key so the
      same relationship appears in multiple buckets (one per group value).
    - ``node_group_by``: attached to node payload; first-seen wins per node.
      This is what a ``field`` clustering anchor reads.
    - ``null_policy``: how numeric casts of empty / null values behave.
    - ``edge_weight_field`` / ``forward_properties``: legacy panel-level
      equivalents of ``Projection.weight`` / ``Projection.properties``, used
      when a projection doesn't carry its own.
    """

    query: "AnnotationQuery"           # noqa: F821 — forward ref to avoid import cycle
    projections: list[Projection] = field(default_factory=list)
    triplet_field: str | None = None
    """Back-compat single-triplet form. When ``projections`` is empty this
    synthesizes one projection over the named array — so every caller written
    before projections existed keeps working unchanged, and callers can migrate
    one at a time. Node roles fall back to the canonical triplet keys, and the
    read side COALESCEs across the whole alias family, so a schema that says
    ``head``/``tail`` still resolves."""
    dedup: Literal["exact", "normalized"] = "exact"
    edge_weight_field: str | None = None
    edge_weight_mode: Literal[
        "count",
        "property",
        "sum_property",
        "avg_property",
        "max_property",
        "count_times_property",
    ] = "count"
    forward_properties: list[ForwardPropertySpec] = field(default_factory=list)
    node_group_by: str | None = None
    edge_group_by: str | None = None
    null_policy: Literal["skip", "zero"] = "skip"
    gql: Any = None
    """Parsed :class:`graph.gql.GraphQuery`. Only its row-scope tier is used
    here — filtered rows never enter the aggregation, and whole projections are
    skipped when ``field:`` excludes them. The graph-shape and traversal tiers
    need the assembled graph and run in ``gql.apply_to_graph``."""
    channels: Any = None
    """Parsed :class:`graph.channels.ChannelQuery` — the binding half of the
    same string. Nothing here filters; it decides what the surviving set
    *does*: what sizes a node, what groups it, what comes off the canvas."""
    doc_place: str | None = None
    doc_time: str | None = None
    """The document rung of each ladder — see :class:`GraphConfig`. Scoped to
    the annotation rather than to a row, so they are read here and applied at
    materialisation to every node the annotation produced."""
    doc_anchors: dict[int, dict[str, Any]] = field(default_factory=dict)
    """``annotation_id -> {place, time}``, accumulated while rows are read.

    Deliberately **not** carried in each atom's ``properties``. An occurrence's
    role-edges carry nothing by design, so a participant reached only that way
    would never see the document's place — and the document rung is precisely
    the one that should apply to everyone the document mentions. Keying it by
    annotation lets the aggregator reach every node regardless of which branch
    minted it."""

    _resolved: bool = field(default=False, repr=False)
    """Latch for :meth:`_resolve`. Role inference reads the DB, so it happens
    once per source at read time rather than per projection."""
    _sections: dict[str, Any] = field(default_factory=dict, repr=False)
    """Array path → what the schema says one row of it holds
    (:class:`~app.api.modules.annotation.bindings.SectionPlan`)."""
    _places: dict[tuple, NodePlace] = field(default_factory=dict, repr=False)
    """One :class:`NodePlace` per distinct place claim read so far, shared by
    every node that carries it."""

    def _schema_map(self) -> Any:
        """A :class:`SchemaMap` over every contract in the query's scope.

        Role inference needs to know what a projection's container actually
        holds — which fields are entity-shaped, which key a triplet uses. That
        answer lives in the schema, and the source had no access to one, so
        ``resolve_projections`` was always called with ``smap=None`` and always
        fell through to the canonical-triplet fallback. A projection over
        ``document.observations[*]`` therefore inferred ``subject_name`` /
        ``object_name`` roles that its rows do not have.

        Schemas come from the query's own scope when the panel declared one
        (``formula.schema_id`` → ``AnnotationQuery.schemas``); then from the
        runs in scope, whose schemas are declared before a single annotation
        lands; otherwise we ask which schemas the scoped annotations actually
        use. Asking the annotations first made a run with no successes yet read
        as a schema with nothing to graph. Maps from several
        schemas **merge**: ``SchemaMap.get`` and ``in_container`` search a flat
        field tuple, so concatenating is exactly right for a run whose
        annotations span more than one contract, and a path resolves against
        whichever schema declares it.
        """
        from app.api.modules.annotation.schema_map import (
            SchemaMap,
            SchemaRefCycleError,
            schema_map_for,
        )

        schema_ids = list(getattr(self.query, "_schema_ids", None) or [])
        run_ids = list(getattr(self.query, "_run_ids", None) or [])
        if not schema_ids and run_ids:
            schema_ids = [r[0] for r in self.query._session.exec(text(
                "SELECT DISTINCT schema_id FROM runschemalink WHERE run_id = ANY(:run_ids)"
            ).bindparams(run_ids=run_ids)).all()]
        if not schema_ids:
            rows = None
            with tolerated(self.query._session, "graph source: schema discovery"):
                clauses, params = self.query._base_where(include_cursor=False)
                rows = self.query._session.exec(text(
                    f"SELECT DISTINCT a.schema_id FROM annotation a "
                    f"WHERE {' AND '.join(clauses)} LIMIT 50"
                ).bindparams(**params)).all()
            if rows is None:
                return SchemaMap()
            schema_ids = [r[0] for r in rows if r[0] is not None]

        from app.api.modules.annotation.models import AnnotationSchema

        fields: list[Any] = []
        vocabularies: dict[str, tuple[str, ...]] = {}
        section_decls: dict[str, dict[str, Any]] = {}
        entity_paths: list[str] = []
        triplet_paths: list[str] = []
        time_paths: list[str] = []
        place_paths: list[str] = []
        for sid in schema_ids:
            schema = self.query._session.get(AnnotationSchema, sid)
            if not schema or not schema.output_contract:
                continue
            try:
                smap = schema_map_for(schema.output_contract)
            except SchemaRefCycleError as e:
                # A cyclic x-ref is a broken schema, not a reason to fail the
                # whole graph — the other schemas in scope still resolve.
                logger.warning("graph source: schema %s has a ref cycle (%s)", sid, e)
                continue
            fields.extend(smap.fields)
            vocabularies.update(smap.vocabularies)
            # **Every index, not just the two the first caller needed.**
            # Carrying only `fields` + `vocabularies` made the merged map claim
            # that no contract in scope declared anything: `section_decls` came
            # back empty, so `derive_projections` fell to its name-table rung
            # for EVERY schema and the whole `x-graph` layer was inert on the
            # graph path. A section the table happens to name (`observations`)
            # looked correct; one it does not (`exhibits`) was inferred into
            # `role: companion`, `node_kind: occurrence` — the opposite of what
            # it declares — and then won the default-table tie-break.
            section_decls.update(smap.section_decls or {})
            entity_paths.extend(smap.entity_paths)
            triplet_paths.extend(smap.triplet_paths)
            time_paths.extend(smap.time_paths)
            place_paths.extend(smap.place_paths)
        return SchemaMap(
            fields=tuple(fields),
            vocabularies=vocabularies,
            section_decls=section_decls,
            entity_paths=tuple(dict.fromkeys(entity_paths)),
            triplet_paths=tuple(dict.fromkeys(triplet_paths)),
            time_paths=tuple(dict.fromkeys(time_paths)),
            place_paths=tuple(dict.fromkeys(place_paths)),
        )

    def _resolve(self) -> None:
        """Fill in node roles (and the legacy single-array fallback) once.

        Deliberately **not** in ``__post_init__``: it reads the database, and
        at construction time the query may not be fully configured yet. Called
        at the top of :meth:`windows`, where the scope is settled.

        This used to run only when ``projections`` was empty *and*
        ``triplet_field`` was set, so a UI-authored projection — which
        deliberately ships ``nodes: []`` meaning "infer from the schema" —
        was read with no roles and skipped entirely. Every projection authored
        in the picker produced zero atoms.
        """
        from app.api.modules.annotation.bindings import plan_schema
        from app.api.modules.annotation.panel_config import (
            GraphConfig,
            resolve_projections,
        )

        if self._resolved:
            return
        self._resolved = True
        cfg = GraphConfig(
            projections=list(self.projections),
            source=self.triplet_field,
            edge_weight_field=self.edge_weight_field,
            forward_properties=list(self.forward_properties),
        )
        smap = self._schema_map()
        self.projections = resolve_projections(cfg, smap=smap)
        self._sections = {s.path: s for s in plan_schema(0, "", smap).sections}

    def windows(self, size: int | None) -> Iterator[tuple[int, int | None, list[GraphAtom]]]:
        """Read the run once, a window of annotations at a time.

        Every projection is an arm of one scan (:meth:`AnnotationQuery.scan`),
        so a window is a slice of **whole annotations** — all their sections
        together, newest first — and the run's values are read once however
        many projections there are. The scan says which rows; what each row
        says is read here, off the element, by :meth:`_reader`.
        """
        from app.api.modules.annotation.query import AnnotationQuery  # local import

        if not isinstance(self.query, AnnotationQuery):
            raise TypeError("AnnotationGraphSource.query must be an AnnotationQuery")

        self._resolve()
        arms, where = [], []
        for proj in filter(self._readable, self.projections):
            clauses, params = self._row_scope(proj, f"gql{len(arms)}")
            if "FALSE" not in clauses:    # a section that cannot answer is not read
                arms.append((proj, list(proj.nodes)))
                where.append((clauses, params))
        if not arms:
            return
        root = {name: path for name, (level, path) in self._scoped().items() if level == "root"}

        readers = [self._reader(proj, roles) for proj, roles in arms]
        scan = self.query.scan(
            [proj.array_path for proj, _ in arms], where=where, only=self._mentions(),
            root=root, window=size,
        )
        for docs, rows, left in scan:
            atoms: list[GraphAtom] = []
            for arm, ann, ord_, elem in rows:
                atoms.extend(readers[arm](ann, ord_, elem, docs[ann]))
            yield len(docs), left, atoms

    def _readable(self, proj: Projection) -> bool:
        """Can this projection yield atoms under the current query? Says why
        not, when the reason is the contract's."""
        from app.api.modules.graph.gql import projection_allowed

        if self.gql is not None and not projection_allowed(self.gql, proj.path):
            return False
        if not proj.array_path:
            logger.warning("projection with empty path skipped: %r", proj.path)
            return False
        roles = proj.nodes
        if not roles and proj.about != "self":
            # A connection with no participants is not a row. But a row that
            # mints a node of its OWN is meaningful without any — an exhibit
            # relates to nothing until something cites it, a named event until
            # an observation says it belongs.
            logger.warning("projection %r has no node roles; skipped", proj.path)
            return False
        if proj.about and proj.about not in ("self", "between") and not any(
            _answers_to(role, proj.about) for role in roles
        ):
            _warn_about_names_no_role(
                proj.path, proj.about, tuple(r.label or r.path for r in roles),
            )
        return True

    def _row_scope(self, proj: Projection, prefix: str = "gql") -> tuple[list[str], dict[str, Any]]:
        """GQL tier 1 for one projection — compiled against its own bindings,
        so a field that calls its predicate ``relation`` still filters. Rows
        dropped here never leave Postgres."""
        if self.gql is None or not self.gql.has_row_scope:
            return [], {}
        from app.api.modules.graph.gql import row_predicate_sql

        return row_predicate_sql(
            self.gql,
            _predicate_sql(proj.predicate) if proj.predicate else "NULL",
            param_prefix=prefix,
            # ``doc.`` climbs to the annotation root, and only this class knows
            # which of its paths live on the element — so it supplies the accessor.
            doc_accessor=self._path_accessor,
            section=_section_of(proj.path),
            sections=self._section_names(),
            ask=self._asked(proj),
        )

    def _mentions(self) -> list[Any]:
        """What the question takes a document to say at all."""
        from app.api.modules.graph.gql import mentions

        if self.gql is None:
            return []
        return mentions(self.gql, {w for proj in self.projections for w in self._reads(proj).words})

    def _asked(self, proj: Projection) -> Callable[[Any, str], tuple[list[str], dict[str, Any]]]:
        """Who, what, where and when, asked of one projection's rows — as the
        filters they are, compiled where every filter is (``AnnotationQuery``),
        so a name is found under whatever spelling the run's merges fold."""
        from app.api.modules.graph.gql import asked

        reads = self._reads(proj)

        def ask(q: Any, prefix: str) -> tuple[list[str], dict[str, Any]]:
            filters = asked(q, reads)
            return (["FALSE"], {}) if filters is None else self.query.compile(
                filters, element_alias="elem", active_explosion=proj.array_path, param_prefix=f"{prefix}_")

        return ask

    def _reads(self, proj: Projection) -> Any:
        """Which of a row's fields say who, what, where and when: the bindings
        the graph is drawn by, plus every other field of the row that names
        something, however deep. The roster it draws on says whether that is a
        place, an occasion, a motive — or, for the rest, someone."""
        from app.api.modules.graph.gql import Reads

        plan = self._sections.get(f"{proj.array_path}[*]")
        names = {path.replace("[*]", ""): frame for path, frame in plan.names.items()} if plan else {}
        for role in proj.nodes:
            path = role.path.replace("[*]", "")
            if not path:          # a roster: the row is the thing it names
                names[path] = plan.frame if plan else None
            elif path not in names:
                names.update(dict.fromkeys(_family(path)))
        time, place = proj.time, proj.place_binding
        site = [p.removesuffix(".name") for p in (place.at, place.start, place.end) if p] if place else []
        what = [p for p in (proj.node_type_path, proj.node_name) if p]
        if proj.predicate:
            what += PREDICATE_KEYS if proj.predicate in PREDICATE_KEYS else [proj.predicate]
        if plan:
            what += [f for f, shape in plan.fields.items() if shape in ("enum_string", "array_string_enum")]

        def framed(*frames: str | None) -> list[str]:
            return [p for p, frame in names.items() if frame in frames and p not in site]

        def paths(found: Iterable[str]) -> tuple[str, ...]:
            row = f"{proj.array_path}[*]"
            return tuple(f"{row}.{p}" if p else row for p in dict.fromkeys(found))

        return Reads(
            words=tuple(w for w in (_section_of(proj.path), proj.label, proj.node_type) if w),
            who=paths(framed(None)),
            what=paths([*what, *framed("event", "interest")]),
            where=paths([*site, *framed("geo")]),
            when=paths(p for p in (time.start or time.at, time.end) if p) if time else (),
        )

    def _scoped(self) -> dict[str, tuple[str, str]]:
        """The panel-wide paths every row carries — the document rung and the
        two group-bys — as ``name -> (level, path)``: read off the element when
        the path explodes one of this graph's own arrays, off the annotation
        root otherwise. The reading side of :meth:`_path_accessor`."""
        named = {
            "doc_place": self.doc_place,
            "doc_time": self.doc_time,
            "edge_group_raw": self.edge_group_by,
            # A computed grouping key is derived from the assembled graph, not
            # read off the row.
            "node_group_raw": None if is_computed_group(self.node_group_by) else self.node_group_by,
        }
        arrays = {p.array_path for p in self.projections}
        out: dict[str, tuple[str, str]] = {}
        for name, path in named.items():
            if not path:
                continue
            ep = parse_explosion(path)
            if ep.is_exploded and ep.array_field in arrays:
                out[name] = ("elem", ep.remainder or "")
            elif ep.is_exploded:
                logger.warning(
                    "AnnotationGraphSource: path %r references an array outside the "
                    "active projections; evaluating at annotation root", path,
                )
                out[name] = ("root", ep.array_field or path)
            else:
                out[name] = ("root", path)
        return out

    def _reader(
        self, proj: Projection, roles: list[NodeRole],
    ) -> Callable[[int, int, Any, tuple[Any, Any, dict[str, Any]]], list[GraphAtom]]:
        """How to read one element of *proj*: ``(annotation, ordinality,
        element, doc) -> atoms``.

        Compiled once per projection from what it binds — who, when, where,
        how much, on what grounds, how it reads — so a row costs a handful of
        lookups on its element, and what it says is one :class:`Facts` shared
        by every atom it fans into.

        **Role values are expanded here** rather than by extra LATERALs. A role
        may be multi-valued (``beguenstigte_firmen[*]`` inside a row), and
        giving each its own LATERAL would make the scan a cross product.
        Fanning in Python keeps one row per element and puts the combinatorics
        where they are cheap and inspectable.

        **A row is only useful if SOMETHING in it resolved.** For a connection
        that means a participant: an edge between nothing and nothing is not a
        row. But a row that mints a node of its own is meaningful without
        participants — an exhibit relates to nothing until something cites it —
        so an ``about: self`` row also passes on its own identity, label, time
        or place.
        """
        about_self = proj.about == "self"
        # ``about: "<role>"`` — the row describes one of its participants.
        subject = (
            proj.about.strip().lower()
            if proj.about and proj.about not in ("self", "between") else None
        )
        who = [
            (
                role, _role_value(role),
                _text_at(role.type_path) if role.type_path else None,
                # What a label template calls this role…
                (role.label or role.path or "").strip().lower(),
                # …and whether the row is about it.
                subject is not None and _answers_to(role, subject),
            )
            for role in roles
        ]

        def bound(path: str | None) -> Callable[[Any], str | None]:
            return _text_at(path) if path else _unbound

        # Time and place read identically — ``{at}`` is a degenerate
        # ``{start, end}``. A place with both ends is a trajectory: the row is
        # at neither endpoint, it spans them.
        when, active, where = proj.time, proj.activity, proj.place_binding
        at_t0 = bound((when.start or when.at) if when else None)
        at_t1 = bound(when.end if when else None)
        at_act0 = bound((active.start or active.at) if active else None)
        at_act1 = bound(active.end if active else None)
        at_place = bound((where.at or where.start) if where else None)
        at_place_to = bound(where.end if where else None)
        at_place_kind = bound(where.kind if where else None)
        at_weight = bound(proj.weight)
        # Occurrences: identity and display are separate concerns. The name is
        # what other rows reference and what dedup keys on; the label is what
        # reads well on a card. And the kind, when one array carries many.
        at_name = bound(proj.node_name)
        at_type = bound(proj.node_type_path)
        shows = [
            (fld, _text_at(fld))
            for fld in _label_fields(proj.node_label, [r.label or r.path for r in roles])
        ] if about_self else []
        # The row's OWN bindings — identity, when, where, how it reads — are
        # what make an ``about: self`` row meaningful by itself.
        own = about_self and bool(
            (when and (when.start or when.at)) or (where and (where.at or where.start))
            or proj.node_name or shows
        )
        vacuous = not who and not own      # nothing to test: every row passes

        at_predicate = _predicate_at(proj.predicate) if proj.predicate else None
        scoped = self._scoped()

        def panel(name: str) -> Callable[[Any, dict[str, Any]], Any]:
            """A panel-wide path: off the element when it explodes one of this
            graph's own arrays, off the annotation root otherwise."""
            level, path = scoped.get(name, (None, ""))
            if level == "elem":
                get = _text_at(path)
                return lambda elem, root: get(elem)
            if level == "root":
                return lambda elem, root: root.get(name)
            return lambda elem, root: None

        doc_place, doc_time = panel("doc_place"), panel("doc_time")
        edge_group, node_group = panel("edge_group_raw"), panel("node_group_raw")
        columns = list(dict.fromkeys(
            _as_triplet_key(fp.field) for fp in proj.properties or self.forward_properties
        ))
        # Evidence: an explicit binding, else the inline convention.
        ev_path = proj.evidence.path if proj.evidence else "justification"
        at_evidence = _value_at(ev_path) if "." in ev_path else (lambda elem: _key(elem, ev_path))
        passes = self._evidence_passes
        occurrence = about_self and proj.node_kind != "entity"
        # Which rung of the place ladder these rows speak from: a seat ("the
        # company is registered there") is weaker than a stated site.
        place_source = "attribute" if subject is not None else "row"
        path, section = proj.path, _section_of(proj.path)

        def read(
            ann: int, ord_: int, elem: Any, doc: tuple[Any, Any, dict[str, Any]],
        ) -> list[GraphAtom]:
            present = vacuous
            per_role: list[tuple[NodeRole, list[tuple[str, str]], bool]] = []
            by_role: dict[str, str] = {}
            for role, get, get_type, called, is_subject in who:
                raw = get(elem)
                if raw is _MISSING:
                    continue
                present = True
                named = _coerce_role_values(raw, role, get_type(elem) if get_type else None)
                if named:
                    per_role.append((role, named, is_subject))
                    if about_self:
                        by_role[called] = ", ".join(n for n, _ in named)
            t0, place, name = at_t0(elem), at_place(elem), at_name(elem)
            shown = {fld: found for fld, get in shows if (found := get(elem)) is not None}
            if not present and not (about_self and (
                t0 is not None or place is not None or name is not None or shown
            )):
                return []

            # The asset rung — the LAST resort of the time ladder, and the only
            # rung that is not a claim: the file's own ``event_timestamp``,
            # never ``created_at``.
            _, asset_time, root = doc
            self._anchor(ann, doc_place(elem, root), doc_time(elem, root), asset_time)

            if columns:
                properties: dict[str, Any] | None = {
                    bare: _text(_key(elem, bare)) for bare in columns
                }
            elif about_self and isinstance(elem, dict):
                # Undeclared contract: the row's own scalars become the node's
                # properties, so `<section>.<column>` addresses the same thing
                # in a filter, a table and a CLUSTER binding. Scalars only — an
                # object or a list is a participant or a justification, and
                # both have homes.
                properties = {
                    k: v for k, v in elem.items()
                    if k not in _GROUNDS_FIELDS and not isinstance(v, (dict, list))
                    and v not in (None, "")
                }
            else:
                properties = None
            evidence = at_evidence(elem)
            if not (isinstance(evidence, dict) and evidence and passes(evidence, proj)):
                evidence = None
            label = None
            if about_self:
                label = _render_label(proj.node_label, shown, by_role)
                if not label and occurrence:
                    # **An address is not a label.** With nothing declared,
                    # identity falls back to `annotation:path:ordinality` —
                    # correct as an identity (stable, never folds two reports
                    # of one meeting) and unusable as a display name: it is
                    # the JSON leaking onto the canvas. The section and the
                    # ordinal say the same thing and read.
                    label = f"{section} #{ord_}"

            facts = Facts(
                t0=t0, t1=at_t1(elem), act0=at_act0(elem), act1=at_act1(elem),
                place=place, place_to=at_place_to(elem), place_kind=at_place_kind(elem),
                place_source=place_source, magnitude=_number(at_weight(elem)),
                evidence=evidence, label=label, occurrence=occurrence,
                properties=properties,
                edge_group=edge_group(elem, root), group=node_group(elem, root),
                interned=self._places,
            )

            # ── What is this row ABOUT? Three deposits of one mechanism. ────
            if about_self:
                # Identity, in precedence order: an identifier the document
                # supplies (``node_name`` — a case number, an exhibit number;
                # it is also what lets another row reference this one), else
                # positional — honest and stable: it never folds two reports
                # of one meeting together, and it does not renumber when a live
                # run adds annotations.
                #
                # A content address over ``(type, participants, when)`` is the
                # natural third rung and is deliberately **not** the default:
                # folding two documents' accounts of one event is a resolution
                # decision, not a silent read-time merge.
                ident = (name.strip() if name else "") or f"{ann}:{path}:{ord_}"
                # The row may name its own kind — one ``observations[*]`` array
                # whose ``kind`` column says payment, meeting or filing. Falls
                # back to the pinned value, then to a generic, so a projection
                # that pins nothing still produces something filterable.
                kind = at_type(elem)
                node_type = (
                    (kind.strip() if kind else "") or proj.node_type
                    or ("Occurrence" if occurrence else "Entity")
                )
                return self._occurrence_atoms(proj, per_role, facts, ann, ident, node_type)
            if subject is not None:
                return self._property_atoms(proj, per_role, facts, ann, subject)
            predicate = (at_predicate(elem) or "") if at_predicate else ""
            return self._connection_atoms(proj, per_role, facts, ann, predicate)

        return read

    def _section_names(self) -> frozenset[str]:
        """Every section name this run has, lowercased.

        A section is addressed by the word the schema author chose for it, so
        this is the vocabulary that decides whether ``observations.magnitude``
        is a qualified path or just a key with a dot in it.
        """
        return frozenset(
            _section_of(p.path) for p in self.projections if getattr(p, "path", None)
        )

    # ── The rows behind the picture ────────────────────────────────────────

    def section_rows(
        self,
        proj: Projection,
        *,
        limit: int = 200,
        cursor: tuple[int, int] | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[int, int] | None, int]:
        """One projection's rows, **whole**, with the same WHERE the graph ran.

        The canvas and the table are two readings of one filter, and this method
        is why that is structural rather than a discipline: it rebuilds the
        clause list from the very same ``_base_where`` + ``_apply_conditions`` +
        ``row_predicate_sql`` sequence the graph's scan runs under. There is no second
        filter implementation that could drift from the first, so ``MVP`` S3
        cannot be violated without deleting code that both paths call.

        Returns ``(items, next_cursor, total, census)``. Each item is
        ``{annotation_id, asset_id, ord, element}`` — the *raw* row object, not
        a projection of it. Selecting columns in SQL would save a few hundred
        bytes per row and cost the thing that matters: ``SHOW:`` could then only
        name columns the query already knew about, and "show me the whole row"
        would need a second round trip. Filtering is what has to push down;
        projection is cosmetic and belongs where the declarations are.

        ``total`` is counted under the same predicate and is deliberately
        **independent of the graph's node cap** — a table that inherited the
        canvas's truncation would report "8 payments" for a run holding 200 and
        be believed.
        """
        from sqlalchemy import text

        from app.api.modules.annotation.query import AnnotationQuery

        if not isinstance(self.query, AnnotationQuery):
            raise TypeError("AnnotationGraphSource.query must be an AnnotationQuery")

        self._resolve()
        session = self.query._session
        arr_path = proj.array_path
        if not arr_path:
            return [], None, 0

        def _where() -> tuple[list[str], dict[str, Any]]:
            clauses, params = self.query._base_where(include_cursor=False)
            self.query._apply_conditions(
                clauses, params, element_alias="elem", active_explosion=arr_path,
            )
            gq_clauses, gq_params = self._row_scope(proj)
            clauses.extend(gq_clauses)
            params.update(gq_params)
            arr_expr, arr_params = jsonb_value_accessor(
                "a.value", arr_path, param_name="rows_arr",
            )
            params.update(arr_params)
            return clauses, params, arr_expr  # type: ignore[return-value]

        clauses, params, arr_expr = _where()  # type: ignore[misc]
        lateral = (
            f"CROSS JOIN LATERAL jsonb_array_elements("
            f"{safe_array_elements(arr_expr)}) WITH ORDINALITY AS elem_idx(elem, ord)"
        )

        counted = session.exec(text(f"""
            SELECT COUNT(*) AS n FROM annotation a {lateral}
            WHERE {' AND '.join(clauses)}
        """).bindparams(**params)).one()
        total = int(getattr(counted, "n", None) or counted[0])

        page_clauses = list(clauses)
        page_params = dict(params)
        if cursor is not None:
            # The LATERAL fans one annotation into many rows, so a scalar cursor
            # on ``a.id`` would drop the tail of any annotation whose array
            # overflows the page.
            page_clauses.append(
                "(a.id < :rows_cur_id "
                "OR (a.id = :rows_cur_id AND elem_idx.ord > :rows_cur_ord))"
            )
            page_params["rows_cur_id"], page_params["rows_cur_ord"] = cursor

        rows = session.exec(text(f"""
            SELECT a.id AS annotation_id, a.asset_id AS asset_id,
                   elem_idx.ord AS ord, elem_idx.elem AS elem
            FROM annotation a {lateral}
            WHERE {' AND '.join(page_clauses)}
            ORDER BY a.id DESC, elem_idx.ord ASC
            LIMIT :rows_lim
        """).bindparams(**page_params, rows_lim=limit)).all()

        items = [
            {
                "annotation_id": r.annotation_id,
                "asset_id": r.asset_id,
                "ord": r.ord,
                "element": r.elem if isinstance(r.elem, dict) else {},
            }
            for r in rows
        ]
        nxt = (
            (rows[-1].annotation_id, rows[-1].ord)
            if len(rows) == limit and rows else None
        )

        # ── The census ───────────────────────────────────────────────────
        #
        # **How often is this column actually filled, across the section — not
        # across the page.** A picker that samples the loaded rows reports a
        # field as empty whenever the page happens to miss it, which is exactly
        # backwards: the fields worth telling someone about are the rare ones.
        # `3 of 480` is a fact about the corpus; `0 of 25` is a fact about
        # scrolling.
        #
        # One pass, same predicate, same LATERAL — so the numbers cannot
        # disagree with the rows above them. Cost is the order of the COUNT(*)
        # already run for `total`, not a new class of work.
        #
        # `jsonb_each` raises on a non-object, and a section of primitives is a
        # legitimate shape, so the element is coerced to `{}` rather than
        # guarded by a WHERE that would silently drop those rows from `total`'s
        # denominator.
        filled_sql = (
            "e.v IS NOT NULL AND e.v <> 'null'::jsonb "
            "AND e.v <> '[]'::jsonb AND e.v <> '\"\"'::jsonb"
        )
        # An array's example is its first element — the point is what a value
        # LOOKS like, and `["A","B"]` renders as JSON rather than as a value.
        example_sql = (
            "CASE WHEN jsonb_typeof(e.v) = 'array' "
            f"THEN {scalar_of('e.v->0')} ELSE {scalar_of('e.v')} END"
        )
        # `{}` means the census RAN and found nothing; `None` means it did not
        # run. The difference is the whole point of reporting coverage — "no
        # row filled this" and "we did not look" must not render alike.
        census: dict[str, dict[str, Any]] | None = None
        # A census must never cost the table.
        with tolerated(session, "section rows: census"):
            crows = session.exec(text(f"""
                SELECT e.k AS key,
                       count(*) FILTER (WHERE {filled_sql}) AS filled,
                       (array_agg(DISTINCT {example_sql})
                          FILTER (WHERE {filled_sql}))[1:4] AS examples
                FROM annotation a {lateral},
                     LATERAL jsonb_each(CASE
                       WHEN jsonb_typeof(elem_idx.elem) = 'object'
                       THEN elem_idx.elem ELSE '{{}}'::jsonb END) AS e(k, v)
                WHERE {' AND '.join(clauses)}
                GROUP BY e.k
            """).bindparams(**params)).all()
            census = {
                r.key: {
                    "filled": int(r.filled or 0),
                    "examples": [x for x in (r.examples or []) if x],
                }
                for r in crows
            }

        return items, nxt, total, census

    def _anchor(self, ann: int, place: Any, when: Any, asset_when: Any) -> None:
        """Remember what the *document* said about where and when it is — and
        what the **file** says about when it is, which is not the same claim.

        One entry per annotation, first non-empty wins: every row of one
        annotation reads the same document fields, so there is nothing to
        reconcile.

        The two time entries are kept apart rather than coalesced here because
        they sit on different rungs. ``time`` is the date the document gives
        itself — a claim, and the model may have got it wrong or left it out.
        ``asset_time`` is the asset's own ``event_timestamp`` — not a claim at
        all, and therefore both more reliable and less specific. The ordering
        between them belongs in :class:`_Documents`, where they are read.
        """
        if not place and not when and not asset_when:
            return
        slot = self.doc_anchors.setdefault(ann, {})
        if place and not slot.get("place"):
            slot["place"] = str(place)
        if when and not slot.get("time"):
            slot["time"] = str(when)
        if asset_when and not slot.get("asset_time"):
            slot["asset_time"] = (
                asset_when.isoformat() if hasattr(asset_when, "isoformat")
                else str(asset_when)
            )

    @staticmethod
    def _connection_atoms(
        proj: Projection,
        per_role: list[tuple[NodeRole, list[tuple[str, str]], bool]],
        facts: Facts,
        ann: int,
        predicate: str,
    ) -> list[GraphAtom]:
        """``about: between`` (or unset) — the row relates its participants."""
        path = proj.path
        # Node atoms for every resolved value. Emitted unconditionally so an
        # entity that relates to nothing still reaches the graph.
        atoms: list[GraphAtom] = [
            NodeRow(ann, name, etype, facts, path, role.label)
            for role, named, _ in per_role for name, etype in named
        ]
        # Edge atoms across *distinct role slots* only — never within one
        # multi-valued role. Bounds edges by roles² instead of values², so a row
        # naming 50 co-participants cannot contribute 1,225 edges and exhaust
        # ``top_n_edges``. Declaring the same path as two roles is the escape
        # hatch for a genuine clique.
        for si, (s_role, s_named, _) in enumerate(per_role):
            for o_role, o_named, _ in per_role[si + 1:]:
                for s_name, s_type in s_named:
                    for o_name, o_type in o_named:
                        # An entity related to itself is noise in any projection.
                        if (s_name.strip().lower() == o_name.strip().lower()
                                and s_type.strip().lower() == o_type.strip().lower()):
                            continue
                        atoms.append(TripletRow(
                            ann, s_name, s_type, predicate, o_name, o_type,
                            facts=facts, source_path=path,
                            subject_role=s_role.label, object_role=o_role.label,
                        ))
        return atoms

    @staticmethod
    def _occurrence_atoms(
        proj: Projection,
        per_role: list[tuple[NodeRole, list[tuple[str, str]], bool]],
        facts: Facts,
        ann: int,
        name: str,
        node_type: str,
    ) -> list[GraphAtom]:
        """``about: self`` — the row is a thing, and gets a node of its own.

        One occurrence node carrying the row's **own** when, where, magnitude
        and grounds, plus one role-labelled edge to each participant, which
        carries only what describes the row as a whole
        (:meth:`Facts.for_edges`). An ``entity`` node is minted the same way
        and simply does not claim to have happened — see
        ``Projection.node_kind``.

        Edges run occurrence → participant, so a row with N participants costs
        N edges rather than N² — and no pair edge is invented between two
        participants who were merely present in the same row.
        """
        path, ties = proj.path, facts.for_edges()
        atoms: list[GraphAtom] = [NodeRow(ann, name, node_type, facts, path, proj.label)]
        for role, named, _ in per_role:
            for pname, ptype in named:
                atoms.append(TripletRow(
                    ann, name, node_type, role.label or "participant", pname, ptype,
                    facts=ties, source_path=path,
                    subject_role=proj.label, object_role=role.label,
                ))
        return atoms

    @staticmethod
    def _property_atoms(
        proj: Projection,
        per_role: list[tuple[NodeRole, list[tuple[str, str]], bool]],
        facts: Facts,
        ann: int,
        subject: str,
    ) -> list[GraphAtom]:
        """``about: "<role>"`` — the row describes one participant.

        Its bindings land **on that participant's node** and nothing new is
        minted. This is how a schema gives an entity an interval-valued property
        — a company's registered office, a person's term of office — when the
        entity slot itself is a closed ``{name, type}`` shape.

        Other roles still become nodes (a place named here is a real place), but
        say nothing of them: the row is about the subject, not about them.
        A ``predicate`` turns the description into a visible edge as well;
        without one the value is an anchor and nothing is drawn.
        """
        path = proj.path
        atoms: list[GraphAtom] = [
            NodeRow(ann, pname, ptype, facts if is_subject else _NOTHING, path, role.label)
            for role, named, is_subject in per_role for pname, ptype in named
        ]
        described: list[tuple[str, str]] = []
        for _, named, is_subject in per_role:
            if is_subject:
                described = named
        # The row may name nobody to describe: roles with no value are left out
        # of ``per_role``, so this is a blank in one row far more often than a
        # contract that names no such role; that case is said once, by
        # :meth:`_readable`.
        if described and proj.predicate:
            for role, named, is_subject in per_role:
                if is_subject:
                    continue
                for s_name, s_type in described:
                    for o_name, o_type in named:
                        atoms.append(TripletRow(
                            ann, s_name, s_type, proj.predicate, o_name, o_type,
                            source_path=path, subject_role=subject, object_role=role.label,
                        ))
        return atoms

    @staticmethod
    def _evidence_passes(ev: dict, proj: Projection) -> bool:
        """Apply an ``EvidenceBinding.where`` filter, if one is declared."""
        if not proj.evidence or not proj.evidence.where:
            return True
        return all(
            str(ev.get(k, "")).strip().lower() == str(v).strip().lower()
            for k, v in proj.evidence.where.items()
        )

    def _path_accessor(
        self,
        path: str,
        *,
        param_prefix: str,
    ) -> tuple[str, dict[str, Any]]:
        """Resolve a dotted path to a SQL text accessor.

        Paths scoped to a projection's own array evaluate on the lateral
        ``elem`` alias; annotation-root paths evaluate on ``a.value``. Used for
        the aggregation-level ``node_group_by`` / ``edge_group_by``, which are
        panel-wide rather than per-projection.
        """
        ep = parse_explosion(path)
        if ep.is_exploded:
            arrays = {p.array_path for p in self.projections}
            if ep.array_field in arrays:
                return jsonb_accessor(
                    "elem", ep.remainder or "", param_name=param_prefix,
                )
            logger.warning(
                "AnnotationGraphSource: path %r references an array outside the "
                "active projections; evaluating at annotation root", path,
            )
            return jsonb_accessor(
                "a.value", ep.array_field or path, param_name=param_prefix,
            )
        return jsonb_accessor("a.value", path, param_name=param_prefix)


# ─── Role and predicate accessors ───────────────────────────────────────────


def _answers_to(role: NodeRole, about: str) -> bool:
    """Whether a projection's ``about`` names this role: by its label, or by the
    field it reads. A field with a title is labelled by the title, while the
    contract's author wrote the key."""
    names = {(role.label or "").strip().lower(), role.path.removesuffix("[*]").strip().lower()}
    return about.strip().lower() in names - {""}


@functools.lru_cache(maxsize=1024)
def _warn_about_names_no_role(path: str, about: str, roles: tuple[str, ...]) -> None:
    """Said once a process: this is the contract's mistake, the same for every
    row and every read. A row that merely names no subject is not one."""
    logger.warning(
        "projection %r: about=%r names none of its roles (%s); its rows describe nothing",
        path, about, ", ".join(roles) or "none",
    )


def _sql_lit(s: str) -> str:
    return s.replace("'", "''")


# ─── Reading an element ─────────────────────────────────────────────────────
#
# What a row says is read here, off the element the scan shipped whole. These
# are the reading twins of ``core.filters``' SQL accessors and answer as those
# do, so a path means the same thing whether a filter compares it in Postgres
# or a projection reads it here.

_MISSING: Any = object()
"""SQL NULL: the key is not there. Distinct from ``None``, which is JSON
``null`` — a value, and one that counts as present."""


def _key(node: Any, key: str) -> Any:
    """``node -> 'key'``. Only an object has keys."""
    return node.get(key, _MISSING) if isinstance(node, dict) else _MISSING


def _dig(node: Any, parts: Sequence[str]) -> Any:
    """``node #> '{a,b}'``: keys through objects, indices through arrays."""
    for part in parts:
        if isinstance(node, dict):
            node = node.get(part, _MISSING)
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
        if node is _MISSING:
            return _MISSING
    return node


def _text(value: Any) -> str | None:
    """``value #>> '{}'``: a scalar as its text, an object or array as JSON,
    nothing for ``null`` or a missing key."""
    if value is None or value is _MISSING:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _conventions(path: str) -> list[Callable[[Any], Any]]:
    """A dotted path under each storage convention — flat key, nested path and,
    for ``document.…``, the unwrapped root (``filters._path_branches``)."""
    parts = path.split(".")
    if len(parts) == 1:
        return [lambda node: _key(node, path)]
    reads: list[Callable[[Any], Any]] = [
        lambda node: _key(node, path),
        lambda node: _dig(node, parts),
    ]
    if parts[0] == "document":
        rest = parts[1:]
        reads.append(
            (lambda node: _key(node, rest[0])) if len(rest) == 1
            else (lambda node: _dig(node, rest))
        )
    return reads


def _text_at(path: str) -> Callable[[Any], str | None]:
    """A path as text: the first convention that yields any
    (``filters.jsonb_accessor``)."""
    reads = _conventions(path)
    if len(reads) == 1:
        read = reads[0]
        return lambda node: _text(read(node))

    def at(node: Any) -> str | None:
        for read in reads:
            found = _text(read(node))
            if found is not None:
                return found
        return None

    return at


def _value_at(path: str) -> Callable[[Any], Any]:
    """A path as its value: the first convention that has the key at all — a
    JSON ``null`` is a value and wins (``filters.jsonb_value_accessor``)."""
    reads = _conventions(path)

    def at(node: Any) -> Any:
        for read in reads:
            found = read(node)
            if found is not _MISSING:
                return found
        return _MISSING

    return at


def _family(path: str) -> tuple[str, ...]:
    """A role's path, or every spelling of it when it is a triplet's endpoint."""
    return next((keys for keys in (SUBJECT_NAME_KEYS, OBJECT_NAME_KEYS) if path in keys), (path,))


def _role_value(role: NodeRole) -> Callable[[Any], Any]:
    """A node role's raw value on an element.

    Three shapes to cover:

    * empty path — the element *is* the entity (an entity roster).
    * a triplet endpoint — the first key of the whole alias family, so a row
      that says ``head`` still resolves for a role declared as ``subject_name``.
      This is why the alias sets live in ``schema_map`` rather than here.
    * anything else — the value at that key, whether it's an entity object, a
      bare string, or an array of either. ``_coerce_role_values`` coerces.
    """
    if not role.path:
        return lambda elem: elem

    keys = _family(role.path)
    if len(keys) > 1:
        def first(elem: Any) -> Any:
            for k in keys:
                found = _key(elem, k)
                if found is not _MISSING:
                    return found
            return _MISSING

        return first

    parts = [p for p in role.path.replace("[*]", "").split(".") if p]
    if len(parts) == 1:
        return lambda elem: _key(elem, parts[0])
    return lambda elem: _dig(elem, parts)


def _predicate_at(path: str) -> Callable[[Any], str | None]:
    """A projection's predicate as text — the reading twin of
    :func:`_predicate_sql`, alias family included."""
    if path in PREDICATE_KEYS:
        def first(elem: Any) -> str | None:
            for k in PREDICATE_KEYS:
                found = _text(_key(elem, k))
                if found is not None:
                    return found
            return None

        return first
    parts = [p for p in path.replace("[*]", "").split(".") if p]
    if len(parts) == 1:
        return lambda elem: _text(_key(elem, parts[0]))
    return lambda elem: _text(_dig(elem, parts))


def _predicate_sql(path: str) -> str:
    """Text accessor for a projection's predicate.

    COALESCEs the alias family when the declared path is one of the known
    predicate keys — same reasoning as the role families.
    """
    if path in PREDICATE_KEYS:
        return "COALESCE(" + ", ".join(f"elem->>'{k}'" for k in PREDICATE_KEYS) + ")"
    parts = [p for p in path.replace("[*]", "").split(".") if p]
    if len(parts) == 1:
        return f"elem->>'{_sql_lit(parts[0])}'"
    return "elem #>> '{" + ",".join(_sql_lit(p) for p in parts) + "}'"


def _coerce_role_values(
    raw: Any, role: NodeRole, explicit_type: Any = None,
) -> list[tuple[str, str]]:
    """A role's raw JSONB → the ``(name, type)`` pairs it names.

    Accepts every shape the model actually produces: an entity object, a bare
    string (it emits those often enough that dropping them loses real
    mentions), or an array of either. Type precedence is explicit sibling
    column → the entity object's own ``type`` → the role's declared constant.
    """
    fallback = (
        str(explicit_type).strip() if isinstance(explicit_type, str) and explicit_type.strip()
        else (role.type_const or "")
    )

    def one(node: Any) -> list[tuple[str, str]]:
        if isinstance(node, str):
            n = node.strip()
            return [(n, fallback)] if n else []
        if isinstance(node, dict):
            name = node.get("name")
            if not isinstance(name, str) or not name.strip():
                return []
            own = node.get("type")
            etype = own.strip() if isinstance(own, str) and own.strip() else fallback
            return [(name.strip(), etype)]
        if isinstance(node, list):
            out: list[tuple[str, str]] = []
            for item in node:
                out.extend(one(item))
            return out
        return []

    return one(raw)


_LABEL_TOKEN = re.compile(r"\{([^{}]+)\}")


def _label_fields(
    node_label: str | None, role_labels: Iterable[str] = (),
) -> list[str]:
    """Element-relative paths a ``node_label`` needs SELECTED.

    A plain path selects itself; a template selects each ``{field}`` it
    interpolates. Returns ``[]`` when there is nothing to read.

    A token naming a **role** is excluded, because the row already carries that
    value in a better form: the element's ``by`` is the entity object's raw
    JSON, while the reader has the resolved participant *names* in hand by the
    time the label is rendered.
    """
    if not node_label or not node_label.strip():
        return []
    tokens = _LABEL_TOKEN.findall(node_label)
    if not tokens:
        return [node_label.strip()]
    roles = {r.strip().lower() for r in role_labels if r and r.strip()}
    return [t.strip() for t in tokens if t.strip() and t.strip().lower() not in roles]


#: Characters a template uses to join its parts. Stripped from either end once
#: substitution is done, so an empty token cannot leave a dangling separator.
_LABEL_JOINERS = " ·→-–—:,;/|"


def _tidy_label(rendered: str) -> str | None:
    """Collapse a filled template into something that reads.

    ``"{kind} · {by} → {to}"`` on a row with no ``to`` renders
    ``"testimony · Todd Blanche → "``. Rather than growing conditional syntax
    for the template — which would make it a language — the separators are
    simply cleaned off the ends afterwards. Empty in, ``None`` out, so the
    caller falls back to identity.
    """
    out = re.sub(r"\s+", " ", rendered).strip()
    # Collapse a RUN of structural joiners, preferring `·`. An empty token in
    # the middle leaves two adjacent — `payment · P2 → · 2016-01-12` when `to`
    # is blank — and trimming only the ends never reaches it.
    #
    # `·` wins because an ARROW claims a relationship between two participants:
    # collapsing to it left `testimony · Maxwell → 2016-04-22`, which reads as
    # though the date were the thing testified to. A dot merely separates.
    #
    # Only `·` and `→`, never the wider trim set: `-` is structural at the edges
    # of a label and a legitimate character inside one, so including it here
    # turned `2016-01-12` into `2016- 01- 12`.
    out = re.sub(
        r"\s*([·→])(?:\s*[·→])+\s*",
        lambda m: " · " if "·" in m.group(0) else f" {m.group(1)} ",
        out,
    )
    while out and out[-1] in _LABEL_JOINERS:
        out = out[:-1].rstrip()
    while out and out[0] in _LABEL_JOINERS:
        out = out[1:].lstrip()
    return out or None


def _render_label(
    node_label: str | None,
    shown: Mapping[str, str],
    by_role: Mapping[str, str],
) -> str | None:
    """An occurrence's display name — a field's value, or a filled template.

    ``shown`` is what the row's label fields (:func:`_label_fields`) read as;
    ``by_role`` is who took part, by role.

    ``"{from_place} → {to_place}"`` reads far better on a card than either
    endpoint alone. A token that resolved to nothing renders empty rather than
    leaking the placeholder; a template that resolved to nothing at all yields
    None so the caller falls back to identity.

    **A token may name a role**, and that is the useful case for the observation
    model. An occurrence is identified by what it *is* and labelled by what
    reads well, and what reads well is almost always who was in it: bound to the
    row's own ``kind`` column alone, every act in a section renders under the
    same word — a list of fourteen rows all called "testimony". Roles resolve
    from the participants already read for the edge atoms.
    """
    if not node_label or not node_label.strip():
        return None

    def value(fld: str) -> str:
        key = fld.lower()
        return by_role[key] if key in by_role else shown.get(fld, "")

    if _LABEL_TOKEN.search(node_label):
        return _tidy_label(_LABEL_TOKEN.sub(lambda m: value(m.group(1).strip()), node_label))
    return _tidy_label(value(node_label.strip()))


def _number(text: Any) -> float | None:
    """A bound weight as a number, if it is one."""
    if text is None:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _unbound(_elem: Any) -> None:
    """What a binding the projection does not declare reads as."""
    return None


def _as_triplet_key(field: str) -> str:
    """Reduce a field reference to its bare key.

    Pickers emit full paths like ``document.triplets[*].weight``, but
    ``forward_properties`` and weight fields name a key *inside* the exploded
    element. Strip the prefix so SQL and the Python consumers agree.
    """
    s = field.rstrip()
    if s.endswith("[*]"):
        s = s[:-3]
    return s.rsplit(".", 1)[-1] if "." in s else s


# ─── PersistentGraphSource (materialized) ───────────────────────────────────


@dataclass
class PersistentGraphSource:
    """Materialized source: reads the ``GraphEdge`` table.

    Windows by edge id ascending. Entry metadata comes from ``CanonEntry`` via
    join. The DB-side columns are ``source_entry_id`` / ``target_entry_id``
    (graph-theory neutral); the projected fields keep the ``subject_*`` /
    ``object_*`` names that the streaming triplet shape expects (LLM-facing
    contract).
    """

    session: Session
    graph_id: int | None
    infospace_id: int
    order: Literal["id", "weight"] = "id"

    def windows(self, size: int) -> Iterator[tuple[int, int | None, list[TripletRow]]]:
        last_id: int | None = None
        while True:
            params = {"iid": self.infospace_id, "stream_lim": size}
            where = ["ge.infospace_id = :iid"]
            if self.graph_id is not None:
                where.append("ge.graph_id = :gid")
                params["gid"] = self.graph_id
            if last_id is not None:
                where.append("ge.id > :stream_cursor")
                params["stream_cursor"] = last_id

            sql = text(f"""
                SELECT
                    ge.id AS edge_id,
                    ge.annotation_id,
                    src.canonical     AS subject_name,
                    src.type          AS subject_type,
                    ge.predicate      AS predicate,
                    tgt.canonical     AS object_name,
                    tgt.type          AS object_type
                FROM graphedge ge
                JOIN canon_entry src ON src.id = ge.source_entry_id
                JOIN canon_entry tgt ON tgt.id = ge.target_entry_id
                WHERE {' AND '.join(where)}
                ORDER BY ge.id ASC
                LIMIT :stream_lim
            """).bindparams(**params)

            rows = self.session.exec(sql).all()
            if not rows:
                return

            yield len(rows), None, [
                TripletRow(
                    annotation_id=row.annotation_id,
                    subject_name=row.subject_name or "",
                    subject_type=row.subject_type or "",
                    predicate=row.predicate or "",
                    object_name=row.object_name or "",
                    object_type=row.object_type or "",
                )
                for row in rows
            ]

            last_id = rows[-1].edge_id
            if len(rows) < size:
                return


# ─── The fold ───────────────────────────────────────────────────────────────
#
# A graph is a fold over atoms. Every node and every edge is a *slot*: what the
# rows read so far say about one thing. A slot only grows, and each of its
# parts combines in one of four ways —
#
#     counts add · sets union · spans widen · a first stays first
#
# — so the same moves absorb a row, fold a typeless mention into its typed
# twin, and would join two partial readings of one run.


class Stat:
    """A running number — how many, their sum, the largest, the first — which
    is every aggregate an edge weight or a forwarded property can ask for."""

    __slots__ = ("n", "sum", "max", "first")

    def __init__(self) -> None:
        self.n, self.sum, self.max, self.first = 0, 0.0, None, None

    def add(self, x: float) -> None:
        if not self.n:
            self.first = x
        self.n += 1
        self.sum += x
        if self.max is None or x > self.max:
            self.max = x

    def of(self, agg: str) -> float | None:
        """``first`` | ``sum`` | ``avg`` | ``max`` — nothing when nothing was a number."""
        if not self.n:
            return None
        return self.sum / self.n if agg == "avg" else getattr(self, agg)


class Node:
    """What the rows say about one entity or occurrence."""

    __slots__ = (
        "id", "ident", "type", "label", "occurrence", "mentions", "weight", "span", "activity",
        "places", "magnitude", "group", "properties", "paths", "roles",
        "annotations", "evidence", "about", "dated",
    )

    def __init__(self, id: str, ident: str, type: str) -> None:
        self.id = id
        # Identity and display are **separate**, and both are kept.
        #
        # ``ident`` is the string the row was named by — a document-supplied
        # reference ("TX-1", "EX-4") or the positional fallback. It is what
        # another row points at, and therefore what the typeless fold has to
        # match on: the model links statements by names the *document*
        # supplies, so evidence saying ``supports: "TX-1"`` must reach the
        # transfer called TX-1.
        #
        # ``label`` is what reads on a card. An occurrence identified by a
        # case number should still show "€4m Acme → Bellweather".
        self.ident, self.type = ident, type
        self.label: str | None = None
        self.occurrence = False
        self.mentions = 0
        self.weight = 0                 # of the edges it is an end of
        self.span: Span | None = None
        self.activity: Span | None = None
        self.places: dict[tuple, NodePlace] = {}
        self.magnitude: float | None = None
        self.group: Any = None
        self.properties: dict[str, Any] = {}
        self.paths: set[str] = set()
        self.roles: set[str] = set()
        self.annotations: set[int] = set()
        self.evidence: dict[Any, dict[str, Any]] = {}
        # What the documents it is in say of everything in them.
        self.about: dict[str, NodePlace] = {}
        self.dated: str | None = None

    def mentioned(self, annotation: int, place: NodePlace | None, date: str | None) -> None:
        """Take in an annotation that names this node, and what its document
        says of everything in it — the weakest rung of both ladders.

        **A document places and dates everything it mentions — weakly.** "This
        filing concerns Malta, and is dated 2014" is real information about
        every entity in it, and throwing it away is what leaves half a corpus
        unplaceable and untimed. But it is the *weakest* thing you can say, so
        it is kept apart from what rows say and read last (:meth:`Fold.view`):
        places beside theirs, the earliest date only where they give none.
        """
        self.annotations.add(annotation)
        if place is not None:
            self.about.setdefault(name_key(place.place), place)
        if date is not None and (self.dated is None or date < self.dated):
            self.dated = date

    def absorb(
        self, facts: Facts, path: str | None, role: str | None, group: Any, *, own: bool,
    ) -> None:
        """Take in one atom that names this node.

        ``own`` says whether the atom is the node's **own** row or merely one
        that mentions it — an edge's endpoints are the latter.
        """
        self.mentions += 1
        # An occurrence is never demoted, and the row that minted a node
        # decides how it reads: a row that merely *references* it knows only
        # the identifier. Latching both makes the answer independent of which
        # projection happened to be read first.
        if facts.occurrence:
            self.occurrence = True
        if self.label is None and facts.label:
            self.label = facts.label
        if path:
            self.paths.add(path)
        if role:
            self.roles.add(role)
        if facts.span is not None:
            self.span = _widen(self.span, facts.span)
        if facts.activity is not None:
            self.activity = _widen(self.activity, facts.activity)
        for key, place in facts.places:
            if key not in self.places:
                self.places[key] = place
        if self.magnitude is None:
            self.magnitude = facts.magnitude
        # A row's forwarded fields belong to the node the row is ABOUT, exactly
        # as its date and place do — the occurrence for an ``about: self`` row,
        # the subject for a property row. A deposition's ``modality: denied``
        # must not land on the witness, the person denied about, the case and
        # the exhibit cited: the graph asserting of a *person* what a
        # *statement* said. Edges keep the properties; nodes take only their own.
        if own:
            for field_, value in facts.properties:
                self.properties.setdefault(field_, value)
        # First-seen **non-null** wins, not first-seen: a participant reached
        # through an occurrence's role edge (which carries no group, by design)
        # before its roster row must still take the real value.
        if self.group is None:
            self.group = group
        if facts.evidence_key is not None and facts.evidence_key not in self.evidence:
            self.evidence[facts.evidence_key] = facts.evidence

    def merge(self, other: Node) -> None:
        """Join another slot for the same thing into this one — every part by
        the rule it is absorbed by."""
        self.mentions += other.mentions
        self.weight += other.weight
        self.occurrence = self.occurrence or other.occurrence
        self.label = self.label or other.label
        self.span = _widen(self.span, other.span)
        self.activity = _widen(self.activity, other.activity)
        for key, place in other.places.items():
            self.places.setdefault(key, place)
        if self.magnitude is None:
            self.magnitude = other.magnitude
        if self.group is None:
            self.group = other.group
        for field_, value in other.properties.items():
            self.properties.setdefault(field_, value)
        self.paths |= other.paths
        self.roles |= other.roles
        self.annotations |= other.annotations
        for key, ev in other.evidence.items():
            self.evidence.setdefault(key, ev)
        for key, place in other.about.items():
            self.about.setdefault(key, place)
        self.dated = min(filter(None, (self.dated, other.dated)), default=None)


class Edge:
    """What the rows say about one relationship."""

    __slots__ = (
        "source", "target", "predicate", "role", "weight", "annotations", "paths",
        "span", "activity", "evidence", "number", "properties", "numbers",
    )

    def __init__(self, source: Node, target: Node, predicate: str, role: str | None) -> None:
        self.source, self.target = source, target
        # First-seen original-case spelling: the slot key may be normalized so
        # "Apple Inc." and "apple inc." merge, but we render what was written.
        self.predicate = predicate
        # The role the target plays. On an occurrence edge this is the
        # participant slot (``payer``, ``via``); on a connection it is whatever
        # the object role was called. Role-scoped degree is what turns "340
        # connections" into "``via`` in 340 payments".
        self.role = role
        self.weight = 0
        self.annotations: set[int] = set()
        self.paths: set[str] = set()
        self.span: Span | None = None
        self.activity: Span | None = None
        self.evidence: list[dict[str, Any]] = []
        self.number: Stat | None = None
        self.properties: dict[str, Any] = {}
        self.numbers: dict[str, Stat] = {}


class _Folded(dict):
    """``string -> its dedup form``, each distinct string folded once."""

    def __missing__(self, s: str) -> str:
        folded = self[s] = s.lower().strip()
        return folded


class _Documents(dict):
    """``annotation -> (place, date)``: what its document says of everything in
    it, read once however many nodes it names."""

    def __init__(self, anchors: Mapping[int, dict[str, Any]]) -> None:
        self._anchors = anchors

    def __missing__(self, annotation: int) -> tuple[NodePlace | None, str | None]:
        said = self._anchors.get(annotation) or {}
        place = (said.get("place") or "").strip()
        self[annotation] = read = (
            NodePlace(place=place, source="doc") if place else None,
            # The document's stated date is the more specific claim and wins
            # where it exists; the asset's ``event_timestamp`` catches
            # everything it left empty — which on run #12424 was every single
            # node, because the model wrote nothing into ``document.dated``
            # and there was no rung below it.
            _as_ts(said.get("time")) or _as_ts(said.get("asset_time")),
        )
        return read


class Touched:
    """What a window of atoms changed: each node, with the annotations new to
    it, and each edge."""

    __slots__ = ("nodes", "edges")

    def __init__(self) -> None:
        self.nodes: dict[str, set[int]] = {}
        self.edges: dict[tuple, Edge] = {}


class Fold:
    """A graph being read: slots that absorb atoms, and the view of them.

    **Aggregation is global.** The same triplet seen in N windows updates one
    slot rather than emitting N edges, and caps operate on UNIQUE counts.

    ``view`` does not consume the fold — it can be taken again after more
    atoms arrive, whole or of what they touched.
    """

    def __init__(self, source: GraphSource, *, top_n_edges: int | None) -> None:
        # Optional aggregation config rides on the source; one that exposes
        # none (``PersistentGraphSource``) gets the defaults.
        self.source = source
        self.top_n_edges = top_n_edges
        self.weight_mode: str = getattr(source, "edge_weight_mode", "count")
        self.forwarded: list[ForwardPropertySpec] = list(
            getattr(source, "forward_properties", []) or []
        )
        self.aggs = {_as_triplet_key(fp.field): fp.agg for fp in self.forwarded}
        self.numeric = {f for f, agg in self.aggs.items() if agg != "first"}
        self.edge_grouped = bool(getattr(source, "edge_group_by", None))
        self.node_grouped = bool(getattr(source, "node_group_by", None))
        self.zero_nulls = getattr(source, "null_policy", "skip") == "zero"
        # For the edge key only — display strings keep their casing. Under
        # ``normalized``, "Apple Inc." and "apple inc." collapse into one slot
        # but render as whatever the first-seen row called itself.
        self.folded = _Folded() if getattr(source, "dedup", "exact") == "normalized" else None
        # Edges and nodes are independent registries: an entity that relates to
        # nothing still appears, however it was named.
        self.edges: dict[tuple, Edge] = {}
        self.nodes: dict[str, Node] = {}
        self._spelled: dict[tuple[str, str], Node] = {}
        self._typed = self._typeless = False
        self._documents = _Documents(getattr(source, "doc_anchors", {}))
        self._located: dict[str, tuple[float, float] | None] = {}

    def _node(self, name: str, type_: str) -> Node:
        """The slot a ``(name, type)`` spelling belongs to. The id is derived
        from the case-insensitive form, so spelling variants share one."""
        node = self._spelled.get((name, type_))
        if node is None:
            node_id = _node_id(name, type_)
            node = self.nodes.get(node_id)
            if node is None:
                node = self.nodes[node_id] = Node(node_id, name, type_)
                if (type_ or "").strip():
                    self._typed = True
                else:
                    self._typeless = True
            self._spelled[(name, type_)] = node
        return node

    def absorb(self, atoms: Iterable[GraphAtom]) -> Touched:
        """Take in a window of atoms, and say what it changed."""
        touched, documents = Touched(), self._documents
        entities: list[Node] = []           # known as such before this window

        def touch(node: Node, annotation: int) -> Node:
            new = touched.nodes.get(node.id)
            if new is None:
                new = touched.nodes[node.id] = set()
                if node.mentions and not node.occurrence:
                    entities.append(node)
            if annotation not in node.annotations:
                new.add(annotation)
                node.mentioned(annotation, *documents[annotation])
            return node

        edges, cap = self.edges, self.top_n_edges
        grouped, node_grouped, folded = self.edge_grouped, self.node_grouped, self.folded
        for atom in atoms:
            facts = atom.facts

            # Node atoms carry no relationship — register and move on.
            if isinstance(atom, NodeRow):
                if atom.name:
                    touch(self._node(atom.name, atom.type), atom.annotation_id).absorb(
                        facts, atom.source_path, atom.role,
                        facts.group if node_grouped else None, own=True,
                    )
                continue

            group = facts.edge_group if grouped else None
            if folded is None:
                key = (atom.subject_name, atom.subject_type, atom.predicate,
                       atom.object_name, atom.object_type, group)
            else:
                key = (folded[atom.subject_name], folded[atom.subject_type],
                       folded[atom.predicate], folded[atom.object_name],
                       folded[atom.object_type], group)
            edge = edges.get(key)
            if edge is None:
                # Cap on UNIQUE edges. Once full, drop further new keys but
                # keep aggregating into existing slots so totals stay accurate.
                if cap is not None and len(edges) >= cap:
                    continue
                edge = edges[key] = Edge(
                    self._node(atom.subject_name, atom.subject_type),
                    self._node(atom.object_name, atom.object_type),
                    atom.predicate, atom.object_role,
                )
            touched.edges[key] = edge
            edge.weight += atom.weight
            edge.source.weight += atom.weight
            edge.target.weight += atom.weight
            edge.annotations.add(atom.annotation_id)
            if atom.source_path:
                edge.paths.add(atom.source_path)
            if facts.span is not None:
                edge.span = _widen(edge.span, facts.span)
            if facts.activity is not None:
                edge.activity = _widen(edge.activity, facts.activity)
            if facts.evidence is not None:
                edge.evidence.append(facts.evidence)
            raw = facts.magnitude
            if raw is None and self.zero_nulls:
                raw = 0.0
            if raw is not None:
                if edge.number is None:
                    edge.number = Stat()
                edge.number.add(raw)
            # **Whatever the atom carries, not whatever the panel listed.** The
            # atom carries a field for each of the projection's own
            # declarations (and, on an undeclared contract, for the row's own
            # scalars), so a projection declaring ``modality`` puts it on its
            # EDGES as well as its nodes — which is what lets a denial paint
            # differently from an assertion.
            for field_, value in facts.properties:
                edge.properties.setdefault(field_, value)
                if field_ in self.numeric:
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        continue
                    edge.numbers.setdefault(field_, Stat()).add(number)

            # An edge's endpoints are nodes in their own right — same registry
            # the node atoms use, so intervals and evidence merge across both.
            touch(edge.source, atom.annotation_id).absorb(
                facts, atom.source_path, atom.subject_role,
                facts.group if node_grouped else None, own=False,
            )
            touch(edge.target, atom.annotation_id).absorb(
                facts, atom.source_path, atom.object_role,
                facts.group if node_grouped else None, own=False,
            )

        # An edge is of another kind out of an occurrence (:func:`_edge_kind`),
        # so a node that turned out to be one changed every edge out of it.
        turned = {node.id for node in entities if node.occurrence}
        if turned:
            touched.edges.update(
                (key, edge) for key, edge in edges.items() if edge.source.id in turned)
        return touched

    @property
    def ambiguous(self) -> bool:
        """Whether mentions without a type stand beside typed ones: which of
        them are one node then depends on everything read (:meth:`_whole`)."""
        return self._typed and self._typeless

    def _whole(self) -> tuple[dict[str, Node], dict[str, str]]:
        """Each node with its typeless mention folded in, and where each folded
        id went.

        ``""`` is not a type — it is an absence. Two mentions of "Angela
        Merkel", one saying ``Politician`` and one saying nothing, are the same
        entity with partial information, and keeping them apart defeats the
        point of projecting several fields into one graph.

        **Only when the typed twin is unambiguous.** If a name has two or more
        typed variants (``Washington`` the person and ``Washington`` the
        place), the typeless mention could belong to either, so it stays its
        own node rather than being guessed into one.

        Matched on ``ident``, never on the display name: a row references
        another by the identifier the document gave it, and a readable caption
        must not make an occurrence unreferenceable.
        """
        if not self.ambiguous:
            return self.nodes, {}
        typed: dict[str, list[str]] = {}
        typeless: list[tuple[str, str]] = []
        for node_id, node in self.nodes.items():
            ident = (node.ident or node.label or "").strip().lower()
            if not ident:
                continue
            if (node.type or "").strip():
                typed.setdefault(ident, []).append(node_id)
            else:
                typeless.append((node_id, ident))
        twin = {
            node_id: typed[ident][0] for node_id, ident in typeless
            if len(typed.get(ident, ())) == 1
        }
        whole = {i: n for i, n in self.nodes.items() if i not in twin}
        for old, new in twin.items():
            if whole[new] is self.nodes[new]:
                # Joined into a copy, so the slots themselves stay as read.
                joined = Node(new, whole[new].ident, whole[new].type)
                joined.merge(whole[new])
                whole[new] = joined
            whole[new].merge(self.nodes[old])
        return whole, twin

    def view(
        self, session: Session, infospace_id: int, *,
        top_n_nodes: int | None = None, touched: Touched | None = None,
    ) -> tuple[dict[str, GraphNode], dict[tuple, GraphEdge]]:
        """The graph as read so far, each row under what identifies it: nodes
        ranked and placed, edges weighed.

        Of ``touched``, only the rows a window changed — as they stand now, but
        each node with the annotations new to it, not all it has. Not to be
        asked of an :attr:`ambiguous` fold.
        """
        whole, twin = self._whole()
        wanted = whole if touched is None else {i: whole[i] for i in touched.nodes}

        nodes: dict[str, GraphNode] = {}
        for node_id, node in wanted.items():
            t0, t1 = _ends(node.span)
            a0, a1 = _ends(node.activity)
            places = list(node.places.values())
            place = next((p.place for p in places if p.end != "to"), None)
            # The document rung, below what rows say. **Place is additive**: it
            # joins ``places[]`` tagged ``source: "doc"``, so the ladder can
            # rank it below a stated site and the renderer can never present a
            # filing's subject like a whereabouts. An interest takes none: a
            # motive is not somewhere.
            if node.about and _spatial(node.type):
                named = {name_key(p.place) for p in places}
                places += [p for key, p in node.about.items() if key not in named]
                place = place or strongest_place(places).place
            nodes[node_id] = GraphNode(
                id=node_id, name=node.label or node.ident, type=node.type,
                kind="occurrence" if node.occurrence else "entity",
                # An occurrence's declared kind is its type. Mirroring it means
                # ``type:Payment`` filters occurrences with no new grammar,
                # while ``kind:occurrence`` separates them from entities.
                node_type=node.type if node.occurrence else None,
                magnitude=node.magnitude,
                # Mentions plus incident edge weight, so an entity that is
                # named often but related rarely still ranks.
                frequency=node.mentions + node.weight,
                source_annotation_ids=sorted(
                    node.annotations if touched is None else touched.nodes[node_id]),
                group_value=node.group,
                evidence=list(node.evidence.values()),
                # **Time is a fallback.** Unioning the document's date would
                # stretch every node to it and quietly make the slider lie.
                # Open-ended: it says when it was written, not how long
                # anything lasted.
                t0=node.dated if t0 is None else t0, t1=t1, a0=a0, a1=a1,
                place=place,
                place_to=next((p.place for p in places if p.end == "to"), None),
                places=places,
                source_paths=sorted(node.paths),
                roles=sorted(node.roles),
                properties=dict(node.properties),
            )

        # Geo anchors. One batched lookup against the run's canon — coords land
        # on ``CanonEntry.properties.coords`` via the geocode action, so a node
        # that resolved there gets a hard position for the map/geo layout
        # anchor without the frontend querying anything.
        _attach_coords(session, infospace_id, nodes.values(), self._located)

        if top_n_nodes is not None and len(nodes) > top_n_nodes:
            # Keep highest-frequency nodes; edges among the dropped tail are
            # dropped below. Sort is stable on frequency descending.
            ranked = sorted(nodes.items(), key=lambda kv: kv[1].frequency or 0, reverse=True)
            nodes = dict(ranked[:top_n_nodes])

        edges: dict[tuple, GraphEdge] = {}
        for key, edge in (self.edges if touched is None else touched.edges).items():
            s_id = twin.get(edge.source.id, edge.source.id)
            o_id = twin.get(edge.target.id, edge.target.id)
            # A typeless endpoint folded into its typed twin can make an edge
            # self-referential; drop those rather than render a loop.
            if s_id == o_id:
                continue
            if touched is None and (s_id not in nodes or o_id not in nodes):
                continue                    # an end was cut by the node cap
            t0, t1 = _ends(edge.span)
            a0, a1 = _ends(edge.activity)
            edges[key] = GraphEdge(
                source=s_id, target=o_id,
                predicate=edge.predicate,
                kind=_edge_kind(edge.predicate, edge.role, whole[s_id].occurrence),
                role=edge.role,
                weight=edge.weight,
                computed_weight=self._weight(edge),
                group_value=key[5],
                properties=self._forwarded(edge),
                evidence=list(edge.evidence),
                t0=t0, t1=t1, a0=a0, a1=a1,
                source_paths=sorted(edge.paths),
                source_annotation_ids=sorted(edge.annotations),
            )
        return nodes, edges

    def _weight(self, edge: Edge) -> float | None:
        """An edge's ``computed_weight`` — nothing when the mode reads a
        property and no row carried one."""
        mode, number = self.weight_mode, edge.number
        match mode:
            case "property" | "sum_property" | "avg_property" | "max_property":
                agg = "first" if mode == "property" else mode.removesuffix("_property")
                return number.of(agg) if number else None
            case "count_times_property":
                # "Strong repeating connections get thicker": count × average.
                return float(edge.weight) * number.of("avg") if number else None
        return float(edge.weight)

    def _forwarded(self, edge: Edge) -> dict[str, Any]:
        """An edge's forwarded fields, each by its declared aggregation.

        A field nobody wrote a spec for still forwards, as ``first`` — the only
        aggregation that cannot invent a value, and a modality is a label
        rather than a quantity.
        """
        if not self.aggs:
            return dict(edge.properties)
        out: dict[str, Any] = {}
        for field_ in (*self.aggs, *edge.properties):
            if field_ in out or field_ not in edge.properties:
                continue
            agg = self.aggs.get(field_, "first")
            if agg == "first":
                out[field_] = edge.properties[field_]
            elif (number := edge.numbers.get(field_)) is not None:
                out[field_] = number.of(agg)
        return out


def _bind(source: GraphSource, nodes: list[GraphNode], edges: list[GraphEdge]) -> None:
    """What only the assembled graph can say, written onto its nodes: which
    interests they serve, their size, their cluster."""
    if not nodes:
        # **Clear what the last call decided.** These are module-level slots,
        # so an empty result used to leave the PREVIOUS query's legend standing
        # — "clustered by Interest — 8 groups" printed over a canvas with no
        # nodes at all. A confident sentence about work that did not happen, on
        # exactly the query where the reader most needs to know why they are
        # looking at nothing.
        _LAST_SIZE_LEGEND.clear()
        _LAST_SIZE_NOTES.clear()
        _LAST_CLUSTER_LEGEND.clear()
        _LAST_CLUSTER_NOTES.clear()
        return

    # Computed clustering keys — an interest profile or a role distribution is
    # a property of the assembled graph, so it can only be derived here, once
    # both nodes and edges exist. Overwrites the row-read ``group_value`` when
    # the binding names a computed form.
    node_group_spec: str | None = getattr(source, "node_group_by", None)
    roles_by_path = _roles_by_path(source)
    # **A query that asks for the why-axis gets it.**
    #
    # `converge>` and `contact>` read the interest profile, and the profile was
    # only computed when a panel happened to set `node_group_by:
    # "neighbours:Interest"` — an unrelated field, in a different surface, that
    # nobody connects to the query they just typed. Without it the query parsed,
    # ran, and returned NOTHING, which is the exact failure this language exists
    # to make impossible: a confident empty answer to a well-formed question.
    #
    # The query already says what it needs. `VECTOR:` names the direction and
    # `converge`/`contact` read it, so either is sufficient to ask for the
    # profile; the type comes from what the vector-role sections actually
    # produced, never from the word "Interest".
    if not node_group_spec and _wants_profile(source):
        vector_type = _vector_entity_type(nodes, roles_by_path)
        if vector_type:
            node_group_spec = f"{NEIGHBOUR_PREFIX}{vector_type}"

    attach_neighbour_profiles(
        nodes, edges, node_group_spec, roles_by_path=roles_by_path,
    )

    # Size, and the reasons for it. Server-side because the denominator needs
    # the whole population — a median or a rank computed over the client's
    # capped view is a different number from the same query.
    attach_sizes(nodes, edges, getattr(source, "channels", None))

    # Which pile each node goes in. Beside sizes because both are bindings
    # resolved from declarations onto nodes; unlike sizes, the *geometry* stays
    # on the canvas — this only decides membership.
    attach_clusters(nodes, edges, getattr(source, "channels", None))


def _binds(source: GraphSource) -> bool:
    """Whether :func:`_bind` has anything to say for this query."""
    channels = getattr(source, "channels", None)
    return (
        is_computed_group(getattr(source, "node_group_by", None))
        or _wants_profile(source)
        or (channels is not None and any(channels.get(name) for name in ("WEIGHT", "CLUSTER")))
    )


class Growing:
    """A graph while it is read, newest rows first.

        for read in growing:    how many rows are in, after each window —
                                and once more at the end, ``done``
            growing.total       of how many, where the source says
            growing.part()      the rows the window added or changed
            growing.graph()     everything read so far

    Each is the whole graph of the rows that are in, and the next has all of
    it and more: nodes are added, counts grow, what a first mention said stays.
    Nothing is made until it is asked for.

    When the source carries aggregation config (``edge_weight_mode``,
    ``forward_properties``, ``edge_group_by``, ``node_group_by``):

    - Edge key is ``(subj, subj_type, pred, obj, obj_type, edge_group)`` so
      cross-group instances split into distinct edges.
    - ``computed_weight`` derived per ``edge_weight_mode`` from accumulated
      raw values across everything read.
    - ``forward_properties`` aggregated per declared ``agg``.
    - ``node_group_by`` first-seen non-null wins per node.

    Stops reading once either cap is reached. ``None`` disables a cap —
    unbounded sources should always set both to a sane upper bound. ``shape``
    is done to the assembled graph last: a filter on how it hangs together.
    """

    def __init__(
        self, session: Session, infospace_id: int, source: GraphSource, *,
        top_n_nodes: int | None = 1000, top_n_edges: int | None = 5000,
        window: int | None = None,
        shape: Callable[[list[GraphNode], list[GraphEdge]],
                        tuple[list[GraphNode], list[GraphEdge]]] | None = None,
    ) -> None:
        self._session, self._infospace_id, self._source = session, infospace_id, source
        self._top_n_nodes, self._top_n_edges = top_n_nodes, top_n_edges
        self._window, self._shape = window, shape
        self._fold = Fold(source, top_n_edges=top_n_edges)
        self._touched = Touched()
        self.read, self.done = 0, False
        self.total: int | None = None

    @property
    def capped(self) -> bool:
        """Whether a cap is reached, and reading stops."""
        return (
            (self._top_n_edges is not None and len(self._fold.edges) >= self._top_n_edges)
            or (self._top_n_nodes is not None and len(self._fold.nodes) >= self._top_n_nodes)
        )

    def __iter__(self) -> Iterator[int]:
        for rows, left, atoms in self._source.windows(self._window):
            self._touched = self._fold.absorb(atoms)
            self.read += rows
            self.total = None if left is None else self.read + left
            yield self.read
            if self.capped:
                break
        self._touched, self.done = Touched(), True
        yield self.read

    def part(self) -> tuple[dict[str, GraphNode], dict[tuple, GraphEdge]] | None:
        """The rows the last window added or changed, under what identifies
        them — None where that takes the whole graph to say: which nodes a cap
        or a filter on its shape keeps, sizes and clusters, and whether a
        mention without a type is one node with a typed one."""
        if self._shape is not None or self.capped or self._fold.ambiguous or _binds(self._source):
            return None
        return self._fold.view(self._session, self._infospace_id, touched=self._touched)

    def graph(self) -> GraphResult:
        """Everything read so far, as one graph."""
        by_id, by_key = self._fold.view(
            self._session, self._infospace_id, top_n_nodes=self._top_n_nodes)
        nodes, edges = list(by_id.values()), list(by_key.values())
        _bind(self._source, nodes, edges)
        if self._shape is not None:
            nodes, edges = self._shape(nodes, edges)
        return GraphResult(nodes=nodes, edges=edges)


async def stream_graph(
    session: Session,
    infospace_id: int,
    source: GraphSource,
    *,
    top_n_nodes: int | None = 1000,
    top_n_edges: int | None = 5000,
    chunk_size: int = 500,
) -> AsyncIterator[GraphChunk]:
    """The whole graph in fixed-size chunks, which caps individual SSE frames;
    the chunks arrive together, at the end."""
    graph = await collect_graph(
        session, infospace_id, source,
        top_n_nodes=top_n_nodes, top_n_edges=top_n_edges, chunk_size=chunk_size,
    )
    step = max(chunk_size, 1)
    for i in range(0, max(len(graph.nodes), len(graph.edges)), step):
        yield GraphChunk(nodes=graph.nodes[i:i + step], edges=graph.edges[i:i + step])


#: ``node_group_by`` values that are computed from the assembled graph rather
#: than read off a row. See :func:`attach_neighbour_profiles`.
#: Row keys that are grounds rather than properties — they have their own rail
#: and would be noise in a property bag.
_GROUNDS_FIELDS = frozenset({"justification", "evidence", "grounds", "citation"})

NEIGHBOUR_PREFIX = "neighbours:"
ROLE_PROFILE = "roles"

#: Roles that mean *against*. A profile built by counting alone cannot tell
#: pursuing an interest from frustrating it, so two actors working to defeat the
#: same thing and two working to achieve it come out identically — and an actor
#: who serves X reads as aligned with one who blocks it. Signing the profile is
#: what makes the residual able to find OPPOSITION as well as convergence, which
#: is the whole of "warm in trade, hostile in politics".
OPPOSING_ROLES: frozenset[str] = frozenset({"opposes", "against", "blocks"})


#: Entity types that must never receive a coordinate, however their name reads.
#: A motive is not a location; pinning one to a map would present an inference
#: with the visual authority of a verifiable fact.
NON_SPATIAL_TYPES: frozenset[str] = frozenset({"interest"})


def is_computed_group(spec: str | None) -> bool:
    """Is this ``node_group_by`` derived from the graph rather than read off a row?"""
    return bool(spec) and (spec == ROLE_PROFILE or spec.startswith(NEIGHBOUR_PREFIX))


#: Layout roles whose nodes cannot hold a motive, and so must never accumulate
#: an interest profile.
#:
#: * ``anchor`` — positions from outside. A city, a channel, a docket: the
#:   setting an act happened in, not a party to it. Lisbon and Bari came back
#:   from ``converge>0.4`` scoring as aligned actors, which is a category error
#:   the number gives no hint of: a place has no interests, and two places
#:   "converging" is just two places that hosted similar acts.
#: * ``vector`` — IS the thing being profiled. Profiling it against itself
#:   makes every interest maximally similar to the interests it co-occurs with.
#:
#: Read from what the section DECLARED, never from a type name, so a contract
#: whose places are called ``sites`` and whose interests are called ``motives``
#: is excluded on exactly the same grounds.
NON_PROFILING_ROLES: frozenset[str] = frozenset({"anchor", "vector"})

#: How a pole is spelled into a profile key. Sign is part of the **key**, not
#: the value, and that is the whole fix for cancellation — see
#: :func:`_profile_key`.
POLE_SERVES = "▲"      # ▲
POLE_OPPOSES = "▼"     # ▼


def _profile_key(label: str, opposing: bool) -> str:
    """``opacity`` + a pole → one profile dimension.

    **Sign belongs in the key.** It used to be in the value: serving added
    ``+1`` and opposing added ``-1`` to the same entry, so an actor who both
    pursued and frustrated an interest netted to exactly ``0`` — and a zero
    entry is indistinguishable from an interest they never touched. It was then
    dropped as "no information", when it is the opposite: an actor working both
    sides of the same interest is a finding, and the arithmetic meant to reveal
    stated-versus-revealed was destroying it.

    No sum over one key can hold both "how much" and "which way", because the
    two directions annihilate. Two keys can, and cancellation stops being
    unlikely and starts being **unreachable**.

    What this trades away, stated plainly: two actors on opposite sides of the
    same interest used to cosine to ``-1`` and now cosine to ``0`` — orthogonal
    rather than opposed, because they share no dimension. Reading opposition as
    a negative number was only ever available by accepting cancellation, and
    ambivalence is the more common case. Pair-scoped opposition is a `polar`
    reading and belongs with the rest of that work, not smuggled into a cosine.

    Two parties who both *oppose* the same thing still converge, which is
    correct — they share the ``▼`` dimension, and they do agree.
    """
    return f"{label}{POLE_OPPOSES if opposing else POLE_SERVES}"


def _roles_by_path(source: Any) -> dict[str, str]:
    """``projection path -> declared layout role``, when the source has any."""
    out: dict[str, str] = {}
    for p in getattr(source, "projections", None) or ():
        path = getattr(p, "path", None)
        role = getattr(p, "role", None)
        if path and role:
            out[path] = str(role).strip().lower()
    return out


#: Shape keys whose answer is computed from the interest profile.
_PROFILE_KEYS: frozenset[str] = frozenset({"converge", "contact"})


def _wants_profile(source: Any) -> bool:
    """Does this query need the why-axis computed?

    True when it reads the profile (``converge``/``contact``) or names a
    direction (``VECTOR:``). Both are the analyst saying the question is about
    what the activity serves.
    """
    q = getattr(source, "gql", None)
    if q is not None:
        for c in getattr(q, "shape_conditions", None) or ():
            if str(getattr(c, "key", "")).lower() in _PROFILE_KEYS:
                return True
    chans = getattr(source, "channels", None)
    return bool(chans is not None and hasattr(chans, "get") and chans.get("VECTOR"))


def types_by_role(
    nodes: list[GraphNode], roles_by_path: dict[str, str] | None,
) -> dict[str, list[str]]:
    """``declared layout role -> the entity types its sections produced``.

    Read off the assembled nodes rather than off the contract, because what a
    section *declares* and what it actually minted can differ — a roster nobody
    filled contributes no types, and offering a pane for it would be offering
    an empty one.

    This is what lets a pane be scoped without naming a noun: the panes pane
    preset says ``role: vector`` and this turns that into ``type:Interest`` on
    a contract that says ``interests``, or ``type:Motive`` on one that says
    ``motives``, with neither word appearing anywhere but the schema.
    """
    if not roles_by_path:
        return {}
    counts: dict[str, dict[str, int]] = {}
    for n in nodes:
        t = (n.type or "").strip()
        if not t:
            continue
        for p in (n.source_paths or ()):
            role = roles_by_path.get(p)
            if role:
                # `counts.setdefault(r, {})[t] = counts[r].get(t, 0) + 1` reads
                # as one statement and is two: Python evaluates the RIGHT side
                # first, so `counts[r]` ran before `setdefault` created it and
                # the first node of every role raised KeyError. Bound once,
                # then used.
                bucket = counts.setdefault(role, {})
                bucket[t] = bucket.get(t, 0) + 1
    # Ordered by how much each type actually contributed, so a pane scoped to
    # the top two is scoped to the ones that matter.
    return {
        role: sorted(ts, key=ts.__getitem__, reverse=True)
        for role, ts in counts.items()
    }


def _vector_entity_type(
    nodes: list[GraphNode], roles_by_path: dict[str, str] | None,
) -> str | None:
    """The entity type the vector-role sections produced.

    Read off the assembled nodes rather than assumed, so a contract whose
    directions are called ``motives`` and typed ``Motive`` works exactly as one
    that says ``interests`` and ``Interest`` — the whole point of the
    declaration chain is that no layer below the schema knows either word.
    """
    if not roles_by_path:
        return None
    counts: dict[str, int] = {}
    for n in nodes:
        if not any(roles_by_path.get(p) == "vector" for p in (n.source_paths or ())):
            continue
        t = (n.type or "").strip()
        if t:
            counts[t] = counts.get(t, 0) + 1
    return max(counts, key=counts.__getitem__) if counts else None


def _can_hold_a_motive(node: GraphNode, roles_by_path: dict[str, str] | None) -> bool:
    """Is this node the kind of thing that can want something?

    Decided by the roles its own projections declared, and **any anchor or
    vector role disqualifies it** — not "any participating role qualifies it".

    The difference is the whole fix. Bari is a member of the ``places`` roster
    (``role: anchor``) *and* is referenced by three claim sections that name it
    as where something happened. Under "any participating role wins" it kept a
    profile and came back from ``converge>`` as an aligned actor, which is a
    category error the number gives no hint of: a city has no interests, and
    two cities "converging" is two cities that hosted similar acts.

    Being named as a setting does not make something a party. Where a node
    genuinely is both — an organisation that is also a venue — excluding it is
    the safer error: a fabricated profile entry is a wrong finding, a missing
    one is a visible gap.

    With nothing declared, everything qualifies. A contract that never wrote
    ``x-graph`` behaves exactly as it did, which is the rule the declaration
    chain has followed everywhere else: declaring adds precision, and not
    declaring is not an error.
    """
    if not roles_by_path:
        return True
    return not any(
        roles_by_path.get(p) in NON_PROFILING_ROLES
        for p in (node.source_paths or ())
    )


def attach_neighbour_profiles(
    nodes: list[GraphNode], edges: list[GraphEdge], spec: str | None,
    roles_by_path: dict[str, str] | None = None,
) -> None:
    """Give each node a weighted profile of what it is connected to. In place.

    Some clustering keys are not fields on any row. *"How much of this actor's
    activity serves opacity"* is an aggregate over ``actor → occurrence →
    interest`` weighted by what each act was worth — you cannot read it off the
    row that mentioned the actor, because it is a property of the assembled
    graph. The row-field form of ``node_group_by`` (first-seen wins) is the
    wrong instrument entirely.

    Two computed forms, one mechanism:

    ``neighbours:<Type>``
        The weighted distribution of ``<Type>``-typed nodes reachable in one
        step, **through occurrences**. This is the interest profile —
        ``{opacity: 8.2, financial_gain: 3.1}`` — and it is what makes the
        affinity anchor cluster actors by what they serve. Weight is the
        occurrence's own magnitude when it has one, else 1, so a large act
        pulls harder than a small one.

    ``roles``
        The distribution of roles a node occupies across its incident edges —
        ``{via: 340, employer: 12}``. This is how an intermediary is
        *discovered*: "``via`` in 340 payments" is a finding, "340 connections"
        is not.

    Both land on ``group_value`` as a ``{label: weight}`` map, which the
    frontend's ``affinityOf`` already consumes — a weighted map is precisely
    the vector shape an affinity anchor wants, so clustering needs no new
    force code.

    **Only the neighbour form also lands on ``profile``**, and that asymmetry
    is the point. The convergence residual cosines profiles, and a cosine over
    two role histograms is a confident number about nothing: ``{via: 340}``
    against ``{via: 12}`` scores a perfect 1.0 and means "both are
    intermediaries a lot", which is not alignment. ``group_value`` holds
    whatever the panel asked to group by; ``profile`` holds a semantic vector
    or nothing. See :attr:`GraphNodeData.profile`.
    """
    if not spec:
        return
    by_id = {n.id: n for n in nodes}

    if spec == ROLE_PROFILE:
        profiles: dict[str, dict[str, float]] = {}
        for e in edges:
            if not e.role:
                continue
            for nid in (e.source, e.target):
                bucket = profiles.setdefault(nid, {})
                bucket[e.role] = bucket.get(e.role, 0.0) + float(e.weight or 1)
        for nid, prof in profiles.items():
            if nid in by_id:
                by_id[nid].group_value = prof
        return

    if not spec.startswith(NEIGHBOUR_PREFIX):
        return
    want = spec[len(NEIGHBOUR_PREFIX):].strip().lower()
    if not want:
        return

    # occurrence -> its participants, and occurrence -> the targets we profile.
    # The ROLE is carried along: it is what tells pursuing an interest from
    # working against it, and dropping it here is what made the two identical.
    incident: dict[str, list[tuple[str, str | None]]] = {}
    for e in edges:
        for a, b in ((e.source, e.target), (e.target, e.source)):
            if by_id.get(a) is not None and by_id[a].kind == "occurrence":
                incident.setdefault(a, []).append((b, e.role))

    profiles: dict[str, dict[str, float]] = {}
    for occ_id, members in incident.items():
        occ = by_id[occ_id]
        # **One act, one vote.** Magnitude used to be the weight, and it does
        # not survive real money: a EUR 41,000,000 contract outvoted every
        # unweighted act by seven orders of magnitude, so the cosine between two
        # organisations was decided entirely by contract size and the
        # convergence residual returned nothing at all.
        #
        # That is a category error rather than a tuning problem, and the field's
        # own docstring says why — magnitude is "not a measurement… uncalibrated
        # and not comparable across documents". A quantity that cannot be
        # compared across documents cannot weight a vector that is. It is also
        # incommensurable *within* a run: euros, casualty counts and a
        # model-emitted 1–10 score all land in the same field, so no rescaling
        # (log, percentile, per-interest normalisation) makes them one unit —
        # it only makes the error smaller.
        #
        # The sign is the finding; the size is an artefact of what the document
        # happened to state. Magnitude is not lost: it stays on the occurrence,
        # where `WEIGHT:numeric` reads it as SIZE, which is the question it can
        # actually answer.
        weight = 1.0
        targets = [
            (m, role) for m, role in members
            if (by_id[m].type or "").strip().lower() == want
        ]
        if not targets:
            continue
        target_ids = {m for m, _ in targets}
        for m, _ in members:
            if m in target_ids:
                continue          # a target does not profile itself
            if not _can_hold_a_motive(by_id[m], roles_by_path):
                continue          # a place has no interests — see NON_PROFILING_ROLES
            bucket = profiles.setdefault(m, {})
            for t, role in targets:
                label = by_id[t].name
                # **Two-sided, as a KEY.** Serving and opposing an interest are
                # separate dimensions, so an actor who does both shows up as
                # doing both instead of netting to zero and vanishing. See
                # `_profile_key` for what that buys and what it costs.
                opposing = (role or "").strip().lower() in OPPOSING_ROLES
                key = _profile_key(label, opposing)
                bucket[key] = bucket.get(key, 0.0) + weight

    for nid, prof in profiles.items():
        # Both slots: `group_value` because the panel asked to group by this,
        # `profile` because it is genuinely a semantic vector. The role form
        # above writes only the first — it is a grouping, not an affinity.
        by_id[nid].group_value = prof
        by_id[nid].profile = prof


#: Where :func:`attach_sizes` leaves what it decided, for ``_graph_meta`` to
#: put on the wire. A module-level slot rather than a return value because the
#: assembly path is a generator and threading one more tuple element through it
#: would touch every caller for a string.
_LAST_SIZE_LEGEND: list[str] = []

#: …and what it could not do with what was written. Amber, not neutral.
_LAST_SIZE_NOTES: list[str] = []


def attach_sizes(
    nodes: list[GraphNode], edges: list[GraphEdge], channels: Any,
) -> None:
    """Resolve the ``WEIGHT:`` binding onto ``node.size``. In place.

    No binding, no sizes: an unconfigured panel keeps the renderer's own
    default rather than being silently switched onto a measure nobody asked
    for.
    """
    _LAST_SIZE_LEGEND.clear()
    _LAST_SIZE_NOTES.clear()
    if channels is None or not nodes:
        return
    binding = channels.get("WEIGHT") if hasattr(channels, "get") else None
    if binding is None:
        return

    from app.api.modules.graph.measures import measure_nodes, parse_measure

    spec = parse_measure(binding)
    sized = measure_nodes(spec, nodes, edges)
    for n in nodes:
        n.size = sized.sizes.get(n.id)
    _LAST_SIZE_LEGEND[:] = [f"size: {spec.render()}", *sized.legend]
    _LAST_SIZE_NOTES[:] = sized.notes


def size_legend() -> list[str]:
    """What the last :func:`attach_sizes` decided, for ``meta.legend``."""
    return list(_LAST_SIZE_LEGEND)


def size_notes() -> list[str]:
    """What it could not do with what was written, for ``meta.notes``."""
    return list(_LAST_SIZE_NOTES)


#: What the last :func:`attach_clusters` decided.
_LAST_CLUSTER_LEGEND: list[str] = []

#: …and what it could not do with what was written. Amber, not neutral.
_LAST_CLUSTER_NOTES: list[str] = []

#: The keys the last binding tried, when it placed nothing — so the route can
#: turn "matched no node" into "try these columns".
_LAST_CLUSTER_KEYS: list[str] = []

#: Keys ``CLUSTER:`` understands directly, in the spelling an analyst would
#: reach for. Everything else is looked up in ``node.properties`` and then
#: against the node's declared sections, so a schema's own words work without
#: any of them appearing here.
_CLUSTER_KEYS: dict[str, Any] = {
    "type": lambda n: n.node_type or n.type,
    "kind": lambda n: n.kind,
    "role": lambda n: (sorted(n.roles)[0] if n.roles else None),
    "label": lambda n: n.name,
    "name": lambda n: n.name,
    "place": lambda n: (strongest_place(n.places).place if n.places else n.place),
    "section": lambda n: (
        _section_of(sorted(n.source_paths)[0]) if n.source_paths else None
    ),
}


def _role_neighbour_labels(
    nodes: list[GraphNode], edges: list[GraphEdge], role: str,
) -> dict[str, str]:
    """For each node, the name of what sits in *role* on the acts it is part of.

    **A role is a neighbour, not a property.** `observations.by` names the payer
    slot, and a payer is at the far end of an edge — it never lands in the
    node's property bag, so reading it as a column found nothing however deep
    the path went. This walks the slot instead: node → its occurrences → the
    endpoint whose edge carries that role.

    Depth beyond the role (`observations.by.name`) is the same answer, because
    the name is what a pile is labelled by either way. It is accepted rather
    than refused because a writer who addressed the filter half that way will
    address this half that way too, and a grammar true in one position and
    false in another is worse than one that is simply narrower.
    """
    by_id = {n.id: n for n in nodes}
    want = role.strip().lower()
    # Who fills this role, per occurrence.
    filler: dict[str, str] = {}
    for e in edges:
        if (getattr(e, "role", "") or "").strip().lower() != want:
            continue
        far = by_id.get(e.target)
        if far is not None and far.kind != "occurrence":
            filler.setdefault(e.source, far.name)
    out: dict[str, str] = {}
    incident: dict[str, list[str]] = {}
    for e in edges:
        incident.setdefault(e.source, []).append(e.target)
        incident.setdefault(e.target, []).append(e.source)
    for n in nodes:
        if n.id in filler:            # the act itself
            out[n.id] = filler[n.id]
            continue
        names = sorted({
            filler[m] for m in incident.get(n.id, ()) if m in filler
        })
        if names:
            out[n.id] = names[0]
    return out


def _neighbour_labels(
    nodes: list[GraphNode], edges: list[GraphEdge], want: set[str],
) -> dict[str, str]:
    """For each node, the strongest neighbour whose type is in *want*.

    **The pile is often not a field on the node — it is what the node is
    attached to.** "Which interest does this actor serve", "which place did this
    act happen at": neither is readable off the row that named the actor,
    because it is a property of the assembled graph.

    One step **through occurrences**, because an act is the connective tissue
    rather than a destination: an actor does not touch an interest directly, it
    makes a payment that serves one. Counting only direct edges would find
    nothing for exactly the nodes a reader cares about.

    Ties break on the label, so a node with two equally strong attachments lands
    in the same pile on every render. A cluster that moves when nothing changed
    reads as a finding and is an artefact.
    """
    by_id = {n.id: n for n in nodes}
    adj: dict[str, list[str]] = {}
    for e in edges:
        adj.setdefault(e.source, []).append(e.target)
        adj.setdefault(e.target, []).append(e.source)

    def typed(nid: str) -> str | None:
        n = by_id.get(nid)
        if n is None:
            return None
        t = (n.node_type or n.type or "").strip()
        return t if t.lower() in want else None

    out: dict[str, str] = {}
    for n in nodes:
        scores: dict[str, float] = {}
        for mid in adj.get(n.id, ()):
            m = by_id.get(mid)
            if m is None:
                continue
            label = typed(mid)
            if label:
                # A large act pulls harder than a small one, which is the same
                # weighting `attach_neighbour_profiles` uses.
                scores[m.name] = scores.get(m.name, 0.0) + (m.magnitude or 1.0)
                continue
            if m.kind != "occurrence":
                continue
            for far in adj.get(mid, ()):
                if far == n.id:
                    continue
                f = by_id.get(far)
                if f is not None and typed(far):
                    scores[f.name] = scores.get(f.name, 0.0) + (m.magnitude or 1.0)
        if scores:
            out[n.id] = max(sorted(scores), key=lambda k: scores[k])
    return out


def _section_columns(nodes: list[GraphNode], section: str) -> set[str]:
    """Property keys carried by nodes that came from *section*.

    Only what is actually on the wire, so a suggestion cannot name a column the
    graph does not have — a hint that misfires costs more than no hint, because
    the reader spends a query finding out that it was wrong.
    """
    out: set[str] = set()
    for n in nodes:
        if any(_section_of(p) == section for p in n.source_paths or ()):
            out.update(k for k in (n.properties or {}) if k)
    return out


def attach_clusters(
    nodes: list[GraphNode], edges: list[GraphEdge], channels: Any,
) -> None:
    """Resolve the ``CLUSTER:`` binding onto ``node.cluster``. In place.

    **Which pile, not where the pile goes.** The canvas owns the geometry; this
    owns the key, because the key can name a declaration the client cannot see —
    a role, a place rung, a section. Splitting it the other way is what left
    ``node_group_by`` as a panel field the engine half-understood.

    No binding, no clusters. An unconfigured panel stays force-directed rather
    than being silently partitioned by a key nobody chose — a grouping that
    appears on its own is indistinguishable from a finding.

    A node with no value for the key gets ``None`` rather than a bucket called
    ``""``. Both the honest reading and the useful one: "everything else" is not
    a group, and drawing it as one puts a labelled box around the residue.
    """
    _LAST_CLUSTER_LEGEND.clear()
    _LAST_CLUSTER_NOTES.clear()
    _LAST_CLUSTER_KEYS.clear()
    for n in nodes:
        n.cluster = None
    if channels is None or not nodes:
        return
    binding = channels.get("CLUSTER") if hasattr(channels, "get") else None
    if binding is None:
        return
    keys = [s.path for s in binding.selectors if getattr(s, "path", None)]
    if not keys:
        return

    # **What a key can name, in order.** A reader writing `CLUSTER:Interests`
    # means "pile these by the interest they serve", not "look for a column
    # called Interests" — and the second reading is what made both of the
    # obvious queries do nothing.
    #
    #   type · kind · role · place · section       a reserved key
    #   <section>.<field>                          the data's own column
    #   Location · Interest · Interests            a TYPE or a SECTION, which
    #                                              means the neighbour of that
    #                                              type — one hop, through
    #                                              occurrences
    #   anything else                              a property on the node
    #
    # The third rung is the one that was missing, and it is the useful one: the
    # pile is usually what a node is ATTACHED to rather than a field it carries.
    types = {(n.node_type or n.type or "").strip().lower() for n in nodes}
    types.discard("")
    sections: dict[str, set[str]] = {}
    for n in nodes:
        t = (n.node_type or n.type or "").strip().lower()
        for p in n.source_paths or ():
            if t:
                sections.setdefault(_section_of(p), set()).add(t)

    roles = {r for n in nodes for r in (n.roles or ())}
    neighbours: dict[str, dict[str, str]] = {}
    #: How each key was read, so the bar can SAY it. An inference nobody can see
    #: is indistinguishable from a coincidence — `CLUSTER:Location` quietly
    #: meaning "the place it happened at" is helpful exactly once and confusing
    #: every time after.
    resolved: list[str] = []
    for key in keys:
        leaf = key.rsplit(".", 1)[-1].strip().lower()
        if "." in key:
            # `<section>.<role>` and `<section>.<role>.<field>` — a ROLE is a
            # neighbour, not a column, so it is walked rather than read.
            parts = [p for p in key.split(".") if p]
            slot = next(
                (p.strip().lower() for p in parts[1:] if p.strip().lower() in roles),
                None,
            )
            if slot:
                neighbours[key] = _role_neighbour_labels(nodes, edges, slot)
                resolved.append(f"{key} → whoever fills the {slot} slot")
                continue
            resolved.append(f"{key} → the row's own {leaf}")
            continue
        if leaf in _CLUSTER_KEYS:
            resolved.append(f"{key} → each node's {leaf}")
            continue
        want = {leaf} if leaf in types else sections.get(leaf, set())
        # A section maps to the types it minted, which is how `Interests`
        # reaches `Interest` without either word being written down anywhere.
        if want:
            neighbours[key] = _neighbour_labels(nodes, edges, want)
            named = ", ".join(sorted(want))
            resolved.append(
                f"{key} → the {named} it connects to"
                + ("" if leaf in types else f" (section {leaf})"),
            )
        else:
            resolved.append(f"{key} → a property called {leaf}")

    def read(n: GraphNode, key: str) -> str | None:
        # **A qualified key means the DATA's own field, never the reserved one.**
        # Exactly as in the filter half: `kind:` is the node kind and
        # `observations.kind:` is the column a schema happens to call `kind`.
        # Without this, `CLUSTER:observations.kind` on the mega scenario returned
        # two groups called `entity` and `occurrence` — a confident answer to a
        # question nobody asked, which is the failure mode this grammar exists
        # to remove.
        # A walked key answers first, whether or not it is qualified — the
        # resolution above already decided which mechanism this key needs, and
        # re-deciding it here by counting dots is how the two disagreed.
        if key in neighbours:
            return neighbours[key].get(n.id)
        qualified = "." in key
        leaf = key.rsplit(".", 1)[-1].strip().lower()
        if not qualified:
            fn = _CLUSTER_KEYS.get(leaf)
            if fn is not None:
                v = fn(n)
                return str(v) if v not in (None, "") else None
        v = (n.properties or {}).get(leaf)
        return str(v) if v not in (None, "") else None

    counts: dict[str, int] = {}
    for n in nodes:
        # A comma list is a COMPOUND key: `CLUSTER:type,place` is one pile per
        # distinct pair, not two clusterings fighting for the same node.
        parts = [read(n, k) for k in keys]
        if any(p is None for p in parts):
            continue
        label = " · ".join(p for p in parts if p)
        n.cluster = label
        counts[label] = counts.get(label, 0) + 1

    placed = sum(counts.values())
    _LAST_CLUSTER_LEGEND[:] = [
        f"clustered by {', '.join(keys)} — {len(counts)} groups, "
        f"{placed} of {len(nodes)} nodes"
        + (f", {len(nodes) - placed} with no value" if placed < len(nodes) else ""),
        *(f"  {r}" for r in resolved),
    ]
    if not counts:
        # A binding that placed nothing is not a clustering with zero groups —
        # it is a key this graph does not have, and the canvas will look
        # identical to one with no CLUSTER at all. That has to be visible.
        #
        # **And a note that only says "no" is half a note.** `CLUSTER:<section>`
        # is the commonest miss and the most reasonable thing to type: a section
        # is not a grouping key, because every node in it would land in one
        # pile. What the writer wants is a *column* of that section, and this
        # knows which ones exist — so it names them.
        # **A note that only says "no" is half a note.** `CLUSTER:<section>` is
        # the commonest miss and the most reasonable thing to type — but a
        # section is not a grouping key, because every node in it would land in
        # one pile. What the writer wants is a COLUMN of it, and now that a
        # row's own scalars reach its node, this knows which ones exist.
        hints: list[str] = []
        for key in keys:
            leaf = key.rsplit(".", 1)[-1].strip().lower()
            cols = sorted(_section_columns(nodes, leaf))
            if cols:
                hints.append(
                    f"{leaf} is a section, not a key — try "
                    + ", ".join(f"{leaf}.{c}" for c in cols[:5]),
                )
        _LAST_CLUSTER_NOTES[:] = [
            f"CLUSTER:{','.join(keys)} matched no node"
            + (" — " + "; ".join(hints) if hints else
               " — try type, kind, role, place, section, an entity type, "
               "a section name, or `<section>.<field>`"),
        ]
        # The route enriches this with the section's real columns when the key
        # named one: a section is not a grouping key (every node in it would
        # land in one pile) and what the writer wants is a COLUMN of it. Only
        # the route can say which — a projection that forwards no properties
        # puts nothing on the node, so the columns exist in the row table and
        # nowhere else.
        _LAST_CLUSTER_KEYS[:] = [k.rsplit(".", 1)[-1].strip().lower() for k in keys]


def cluster_legend(nodes: list[GraphNode] | None = None) -> list[str]:
    """What the last :func:`attach_clusters` decided, for ``meta.legend``.

    *nodes* is the **final** node set. Clustering runs inside assembly, before
    the post-tier filters (`type:`, `from:`, `degree>`) remove anything — so the
    tally taken there describes a superset. On a query whose post-tier matched
    nothing the legend read "7 groups, 57 of 93 nodes" over an empty canvas,
    which is the worst moment to be told a confident number: it is exactly when
    the reader is trying to work out why they are looking at nothing.

    Recounted here rather than moved: the *denominator* for sizes genuinely is
    the whole population (that is what `ref:` means), so the two tallies are
    different questions and only this one follows the filter.
    """
    if nodes is None or not _LAST_CLUSTER_LEGEND:
        return list(_LAST_CLUSTER_LEGEND)
    counts: dict[str, int] = {}
    for n in nodes:
        if n.cluster:
            counts[n.cluster] = counts.get(n.cluster, 0) + 1
    placed = sum(counts.values())
    head, *rest = _LAST_CLUSTER_LEGEND
    keys = head.split("clustered by", 1)[-1].split("—")[0].strip()
    return [
        f"clustered by {keys} — {len(counts)} groups, {placed} of {len(nodes)} nodes"
        + (f", {len(nodes) - placed} with no value" if placed < len(nodes) else ""),
        *rest,
    ]


def cluster_notes() -> list[str]:
    """What it could not do with what was written, for ``meta.notes``."""
    return list(_LAST_CLUSTER_NOTES)


def cluster_missed_keys() -> list[str]:
    """Keys the last binding tried and placed nothing with."""
    return list(_LAST_CLUSTER_KEYS)


def _spatial(type_: str | None) -> bool:
    """Whether a node of this type can be somewhere."""
    return (type_ or "").strip().lower() not in NON_SPATIAL_TYPES


def _attach_coords(
    session: Session,
    infospace_id: int,
    nodes: Iterable[GraphNode],
    known: dict[str, tuple[float, float] | None],
) -> None:
    """Fill ``lat``/``lon`` for every node we can place. In place.

    **A canon is an enhancement here, never a requirement.** Coordinates come
    from :func:`graph.places.resolve_places` — located canon entries matched by
    canonical name *or alias* (curated, so they win), then the geocoding
    enricher's canon-free facet cache. One resolver, shared with the overview,
    so the map and the graph cannot place the same name differently.

    Matching is on the lowered place/name string, which is what makes the
    anchor work for non-location entities: an *event* whose ``place`` binding
    says "Berlin" anchors at Berlin without being a Location itself. ``known``
    is what was found so far — each name is looked up once.

    Silent no-op on failure — a graph must still render when nothing is
    geocoded and when a coords payload is shaped unexpectedly.
    """
    # **An interest is never anchored.** Coordinate anchors are for verifiable
    # axes; an interest is imputed, and it must stay affinity-only. Matching on
    # ``name`` would otherwise geocode an interest called "Washington" and pin
    # a motive to a place, which is precisely the category error the model
    # forbids.
    nodes = [n for n in nodes if _spatial(n.type)]
    names = {name_key(n.name) for n in nodes}
    names.update(name_key(p.place) for n in nodes for p in n.places)
    new = names.difference(known, ("",))
    if new:
        with tolerated(session, "graph coords: place resolution"):
            for key, place in resolve_places(session, infospace_id, sorted(new)).items():
                known[key] = (place.lat, place.lon) if place.located else None

    for node in nodes:
        # Each place resolves on its own name — a company's Valletta seat and
        # its Zurich head office are two coordinates on one node, and
        # collapsing them to a single lat/lon is what hides the divergence
        # between where a thing is registered and where it acts.
        for i, entry in enumerate(node.places):
            if pair := known.get(name_key(entry.place)):
                node.places[i] = entry.model_copy(update={"lat": pair[0], "lon": pair[1]})
        # **A place is at itself.** The node's own coordinate comes from its
        # own name where that is known: Trieste, mentioned in a filing about
        # Friuli Venezia Giulia, was once drawn at the region's centroid — the
        # document rung is meant to say "this is weakly about there", not to
        # relocate a place that knows exactly where it is.
        if own := known.get(name_key(node.name)):
            node.lat, node.lon = own
        # Otherwise a node that is somewhere without BEING somewhere — an
        # occurrence at Trieste, an actor with a registered seat — is at the
        # strongest rung it has, so a stated site outranks "the filing is
        # about this region".
        elif located := [p for p in node.places if p.lat is not None]:
            best = strongest_place(located)
            node.lat, node.lon = best.lat, best.lon


async def collect_graph(
    session: Session,
    infospace_id: int,
    source: GraphSource,
    *,
    top_n_nodes: int | None = 1000,
    top_n_edges: int | None = 5000,
    chunk_size: int = 500,
) -> GraphResult:
    """The whole graph, read to its end — bounded by the ``top_n_*`` caps."""
    growing = Growing(
        session, infospace_id, source,
        top_n_nodes=top_n_nodes, top_n_edges=top_n_edges, window=chunk_size,
    )
    for _ in growing:
        pass
    return growing.graph()


#: The place ladder, strongest first. A stated site outranks a seat, which
#: outranks "the filing is about this", which outranks a coordinate we cached.
_RUNG_ORDER: dict[str, int] = {
    "row": 0, "attribute": 1, "canon": 2, "doc": 3, "asset": 4,
}


def strongest_place(places: list[NodePlace]) -> NodePlace:
    """The entry a single scalar should mirror.

    ``places`` accumulates — that is the design, and disagreement between two
    rungs is a finding rather than an error. But `place`, `lat` and `lon` are
    single-valued for callers written before the list existed, and mirroring
    ``places[0]`` mirrored *insertion order*: a node whose only entries came
    from the document rung took whichever annotation happened to stream first.
    """
    return min(places, key=lambda p: _RUNG_ORDER.get(p.source, 9))


def frame_coverage(
    nodes: list[GraphNode], edges: list[GraphEdge],
) -> dict[str, dict[str, int]]:
    """How many nodes each positional frame can actually place. Per frame.

    A frame with 5% fill is not a usable axis, and the failure mode is
    specific: ``anchors.ts`` already warns that a geo layout over sparsely
    geocoded data is "a mostly-empty map with a blob over the ocean". Choosing
    a plane and *then* discovering that is the wrong order, so the counts ride
    on the wire and the control can say so before the click.

    ``of`` is the denominator each frame is answerable for. Interests are never
    geocoded (a motive is not somewhere) and occurrences are what a time frame
    positions, so a flat "out of all nodes" would understate every frame.
    """
    total = len(nodes)
    placeable = [n for n in nodes
                 if (n.type or "").strip().lower() not in NON_SPATIAL_TYPES]

    interest_ids = {n.id for n in nodes
                    if (n.type or "").strip().lower() == "interest"}
    event_ids = {n.id for n in nodes
                 if (n.node_type or n.type or "").strip().lower() == "event"}
    # A node is *in* the interest frame when it reaches one — it has a profile,
    # or it serves/opposes one directly. Same for events, through `during`.
    served = {e.source for e in edges if e.target in interest_ids}
    served |= {e.target for e in edges if e.source in interest_ids}
    during = {e.source for e in edges if e.target in event_ids}
    during |= {e.target for e in edges if e.source in event_ids}

    return {
        "time": {"have": sum(1 for n in nodes if n.t0), "of": total},
        "geo": {"have": sum(1 for n in placeable if n.lat is not None),
                "of": len(placeable)},
        # Placed-by-name, which is what a region cluster needs even with no
        # coordinates — reported separately so a map and a cluster do not look
        # equally impossible.
        "place_named": {"have": sum(1 for n in placeable if n.places),
                        "of": len(placeable)},
        "interest": {"have": len(served | interest_ids), "of": total},
        "event": {"have": len(during | event_ids), "of": total},
    }


@functools.lru_cache(maxsize=1 << 14)
def _edge_kind(predicate: str | None, role: str | None, from_occurrence: bool) -> str:
    """What this edge DOES to the picture. ``sections.EDGE_KINDS``.

    Three rungs, and the order matters — the same ladder every other reading in
    this system walks:

    1. **The conventional vocabulary.** `within`, `part_of`, `during`, `follows`
       — words whose structural meaning is not in doubt. Checked first because
       a containment edge is containment whether it was minted as a role slot
       or as a relation, and asking where it came from would give two answers
       for one fact.
    2. **The structure.** An edge out of an OCCURRENCE is that act's cast: it
       says who was in it, not that two things are related. 104 of run 15010's
       192 edges are this, and drawing them at the weight of a finding is most
       of why the canvas reads as noise.
    3. **Otherwise a relation** — the honest default, because a relation is the
       kind that asserts least about how to draw it.

    Deliberately NOT inferred from the section: a section mints both role edges
    and relation edges depending on its ``about``, so section identity answers a
    different question than this one.
    """
    from app.api.modules.annotation.sections import edge_kind_for

    declared = edge_kind_for(predicate) or edge_kind_for(role)
    if declared:
        return declared
    return "role" if from_occurrence else "relation"


def _section_of(path: str) -> str:
    """``document.observations[*]`` → ``observations``.

    The section's own name, which is what the schema author wrote and therefore
    the only spelling anyone would reach for when addressing it.
    """
    return (path or "").rsplit(".", 1)[-1].removesuffix("[*]").strip().lower()


@functools.lru_cache(maxsize=1 << 17)
def _node_id(name: str, entity_type: str) -> str:
    """Deterministic node ID from name + type. Matches AnnotationQuery.graph()'s
    legacy hashing so ephemeral and persistent sources yield the same ids.

    Cached: a node is touched once per atom that names it, and hashing it
    afresh each time was the build's largest single line."""
    raw = f"{name.lower().strip()}::{entity_type.lower().strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]
