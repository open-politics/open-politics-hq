"""Acts — a graph read back as what happened, and who was in it.

The network draws a row that joins people as one node, with a line to each.
This reads the same nodes and lines back in words: when, what, who in which
role, where, on whose word. It knows no schema: a role is what the schema's own
field is called, and an act is any row that is about itself, whatever section
it stands in. So an answer in the chat and the set lit on the network are one
graph, told twice.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from app.api.modules.annotation import overview as ov
from app.api.modules.graph.decisions import merged
from app.api.modules.graph.gql import GraphQuery
from app.api.modules.graph.rows import grounds
from app.api.modules.graph.schemas import GraphResultData
from app.core.shelf import Shelf

__all__ = ["Act", "Answer", "answer", "asked", "card", "question", "told"]

#: Nodes read for an answer: more than anyone reads, so a question that finds
#: this many is too wide, and is told so.
MOST = 4_000
#: Answers, kept: the chat reads one, the network lights it up, and it is asked
#: again whenever the page is opened.
_SHELF = Shelf("answers", keep=200)
#: With fewer acts than this, what else there is of the same names is worth
#: saying — the word or the date asked for may not be the run's.
FEW = 4


@dataclass(slots=True)
class Act:
    """One thing that happened, as the documents tell it."""

    id: str
    what: str
    name: str
    start: str | None = None
    end: str | None = None
    who: dict[str, list[str]] = field(default_factory=dict)
    """Role → names, in the schema's words."""
    where: list[str] = field(default_factory=list)
    says: dict[str, Any] = field(default_factory=dict)
    """What else the row states — how certain, how much."""
    quote: str | None = None
    annotations: list[int] = field(default_factory=list)


@dataclass(slots=True)
class Answer:
    """What a question finds."""

    q: str
    nodes: list[str]
    """Every node of it, as the run's network names them."""
    acts: list[Act]
    """Latest first; those that give no date last."""
    company: dict[str, list[tuple[str, int]]]
    """Who and what else is in them: type → (name, in how many acts)."""
    links: list[tuple[str, str, str]]
    """Standing relations: (from, how, to)."""
    spread: dict[str, list[tuple[str, int]]]
    """How the acts divide: by type, by year, by each category they state."""
    between: list[tuple[str, str, list[int]]] = field(default_factory=list)
    """Asked from two or more: who or what stands between them — (name, type,
    in how many acts with each), what both meet most often first."""
    capped: bool = False
    """There is more than was read: only the newest documents are in."""
    documents: dict[int, tuple[int, str]] = field(default_factory=dict)
    """Annotation → (asset, title)."""
    around: Answer | None = None
    """The same names in anything at all, where the question itself finds
    little."""
    notes: list[str] = field(default_factory=list)
    """What of the question was not understood."""


def question(
    who: Sequence[str] = (), what: str | None = None, where: str | None = None,
    when: str | None = None, says: str | None = None, *, between: bool = False,
    types: Sequence[str] = (),
) -> str:
    """The graph query a question is. A name may be several, ``A|B``: either.
    ``between`` two or more: not only what they share, but everyone and
    everything that joins them through one step."""

    def quoted(value: str, sep: str = ",") -> str:
        return ",".join('"' + v.strip().replace('"', "") + '"' for v in value.split(sep) if v.strip())

    names = [quoted(n, "|") for n in who if n.strip()]
    if between and len(names) > 1:
        tokens = ["who:" + ",".join(names), *(f"from:{n}" for n in names), "hops:1"]
    else:
        tokens = [f"who:{n}" for n in names]
    tokens += [f"{key}:{quoted(v)}" for key, v in (("what", what), ("where", where), ("says", says)) if v]
    if when:
        tokens.append(f"when:{when.strip()}")
    if types:
        tokens.append("type:" + ",".join(quoted(t) for t in types))
    return " ".join(tokens)


#: Node → (name, type) it goes by, the run's merges in effect.
Named = dict[str, tuple[str, str]]


def _read(scope: ov.RunScope, q: str) -> tuple[GraphResultData, GraphQuery, bool]:
    from app.api.modules.graph.reading import configure, grow

    aq = scope.query()
    source, parsed = configure(aq, q=q)
    growing = grow(aq, source, parsed, top_n_nodes=MOST)
    for _ in growing:
        pass
    return growing.graph(), parsed, growing.capped


def asked(scope: ov.RunScope, q: str) -> dict[str, Any]:
    """An answer as it is passed on: ``nodes`` to light up, whether it was
    ``capped``, ``notes`` on what was not understood, ``told`` in words, and
    its ``card``. Read once for the state a run is in."""
    key = (scope.infospace_id, scope.run_id, ov.frame(scope)["watermark"], q, repr(scope.package_scope),
           [m.model_dump(mode="json") for m in scope.merge_maps],
           sorted(merged(scope.session, [scope.run_id]).items()))
    with closing(_SHELF.open(key)) as kept:
        if (record := kept.next()) is not None:
            return json.loads(record)
    a = answer(scope, q)
    out = {"nodes": a.nodes, "capped": a.capped, "notes": a.notes, "told": told(a), "card": card(a)}
    with _SHELF.write(key) as add:
        add(json.dumps(out, default=str))
    return out


def answer(scope: ov.RunScope, q: str) -> Answer:
    """Read *q* on a run (``overview.RunScope``) — the graph the network draws
    for it, in words."""
    graph, parsed, capped = _read(scope, q)
    one = merged(scope.session, [scope.run_id])
    named = {n.id: one.get((n.name, n.type), (n.name, n.type or "unknown"))
             for n in graph.nodes if n.kind != "occurrence"}
    acts = _acts(graph, named)
    out = Answer(
        q=q, nodes=[n.id for n in graph.nodes], acts=acts,
        company=_company(graph, named), links=_links(graph, named),
        spread=_spread(acts), between=_between(graph, named, parsed.seeds), capped=capped,
        documents=_documents(scope, {a for act in acts for a in act.annotations}),
        notes=list(parsed.notes),
    )
    if len(acts) < FEW and parsed.who and (parsed.what or parsed.where or parsed.when or parsed.says):
        out.around = answer(scope, question(["|".join(names) for names in parsed.who]))
    return out


def _acts(graph: GraphResultData, named: Named) -> list[Act]:
    acts = {
        n.id: Act(
            id=n.id, what=n.type, name=n.name, start=n.t0, end=n.t1,
            where=list(dict.fromkeys(p.place for p in n.places if p.source == "row")),
            says={k: v for k, v in n.properties.items() if v not in (None, "")},
            quote=next((g["quote"] for e in n.evidence if (g := grounds({"evidence": e})) and g["quote"]), None),
            annotations=list(n.source_annotation_ids),
        )
        for n in graph.nodes if n.kind == "occurrence"
    }
    for e in graph.edges:
        if e.role and e.source in acts and e.target in named:
            names = acts[e.source].who.setdefault(e.role, [])
            if named[e.target][0] not in names:
                names.append(named[e.target][0])
    return sorted(acts.values(), key=lambda a: (a.start or "", a.id), reverse=True)


def _within(graph: GraphResultData, named: Named) -> dict[str, set[tuple[str, str]]]:
    """Act → everyone and everything in it."""
    out: dict[str, set[tuple[str, str]]] = {}
    for e in graph.edges:
        if e.role and e.target in named and e.source not in named:
            out.setdefault(e.source, set()).add(named[e.target])
    return out


def _company(graph: GraphResultData, named: Named) -> dict[str, list[tuple[str, int]]]:
    """How many of the acts everyone in them is in, by type."""
    out: dict[str, list[tuple[str, int]]] = {}
    for (name, kind), n in Counter(x for them in _within(graph, named).values() for x in them).most_common():
        out.setdefault(kind, []).append((name, n))
    return out


def _spread(acts: Iterable[Act]) -> dict[str, list[tuple[str, int]]]:
    count: dict[str, Counter[str]] = {}
    for act in acts:
        said = {"type": act.what, "year": act.start[:4] if act.start else "no date"}
        said |= {k: v for k, v in act.says.items() if isinstance(v, str) and len(v) < 40}
        for key, value in said.items():
            count.setdefault(key, Counter())[value] += 1
    # A category repeats; what differs from act to act says nothing here.
    return {k: c.most_common() for k, c in count.items() if len(c) <= max(12, c.total() // 3)}


def _between(
    graph: GraphResultData, named: Named, seeds: Sequence[Sequence[str]],
) -> list[tuple[str, str, list[int]]]:
    if len(seeds) < 2:
        return []

    def side(name: str) -> set[int]:
        return {k for k, asked in enumerate(seeds) if any(a.lower() in name.lower() for a in asked)}

    of = {x: side(x[0]) for x in set(named.values())}
    with_each: dict[tuple[str, str], list[int]] = {}
    for them in _within(graph, named).values():
        sides = set().union(*(of[x] for x in them))
        for x in them:
            if not of[x]:
                counts = with_each.setdefault(x, [0] * len(seeds))
                for k in sides:
                    counts[k] += 1
    found = [(*x, counts) for x, counts in with_each.items() if min(counts)]
    return sorted(found, key=lambda x: (-min(x[2]), -sum(x[2]), x[0]))


def _links(graph: GraphResultData, named: Named) -> list[tuple[str, str, str]]:
    return list(dict.fromkeys(
        (named[e.source][0], e.predicate, named[e.target][0]) for e in graph.edges
        if not e.role and e.source in named and e.target in named
    ))


def _documents(scope: Any, annotations: Iterable[int]) -> dict[int, tuple[int, str]]:
    ids = sorted(annotations)
    if not ids:
        return {}
    rows = scope.session.execute(text("""
        SELECT a.id, s.id, COALESCE(NULLIF(p.title, ''), NULLIF(s.title, ''), 'Untitled')
        FROM annotation a JOIN asset s ON s.id = a.asset_id LEFT JOIN asset p ON p.id = s.parent_asset_id
        WHERE a.id = ANY(:ids) AND a.run_id = :run
    """), {"ids": ids, "run": scope.run_id})
    return {a: (asset, title) for a, asset, title in rows}


# ─── In words ───────────────────────────────────────────────────────────────


def _day(act: Act) -> str:
    if not act.start:
        return "no date"
    start, end = act.start[:10], (act.end or act.start)[:10]
    return start if end == start else f"{start} to {end}"


def _some(found: Sequence[tuple[str, int]], most: int = 12) -> str:
    return ", ".join(f"{name} ({n})" for name, n in found[:most]) + (" …" if len(found) > most else "")


def told(a: Answer, limit: int = 30) -> str:
    """An answer as text to reason over: its acts with their sources, how they
    divide, who else is in them, and what there is where it finds little."""
    documents = {asset for asset, _ in a.documents.values()}
    lines = [
        f"{len(a.acts)} acts in {len(documents)} documents answer {a.q}"
        + (f"; the latest {limit}:" if len(a.acts) > limit else ":" if a.acts else ".")
    ]
    lines += [f"Not understood: {note}" for note in a.notes]
    if a.capped:
        lines.append("There is more: only the newest documents were read. Narrow it by name, year, place or kind.")
    for k, act in enumerate(a.acts[:limit], 1):
        docs = list(dict.fromkeys(a.documents[i] for i in act.annotations if i in a.documents))
        placed = [p for p in act.where if not any(p in names for names in act.who.values())]
        parts = [
            _day(act), act.what, act.name if act.name != act.what else "",
            "; ".join(f"{role}: {', '.join(names[:6])}" + (f" +{len(names) - 6}" if len(names) > 6 else "")
                      for role, names in act.who.items()),
            f"at {', '.join(placed[:3])}" if placed else "",
            ", ".join(f"{key} {value}" for key, value in act.says.items() if len(str(value)) < 60),
            f'"{act.quote[:220]}"' if act.quote else "",
            "; ".join(f"{title[:80]} (asset {asset})" for asset, title in docs[:3]),
        ]
        lines.append(f"{k}. " + " · ".join(p for p in parts if p))
    if len(a.acts) > 1:
        lines += [f"By {key}: {_some(found)}" for key, found in a.spread.items()]
    lines += [f"In them, {kind}: {_some(found)}" for kind, found in a.company.items()]
    if a.between:
        lines.append("Between them — in how many acts with each: " + ", ".join(
            f"{name} [{kind}] {' and '.join(map(str, counts))}" for name, kind, counts in a.between[:25]))
    if a.links:
        lines.append("Standing links: " + "; ".join(f"{s} — {how} → {t}" for s, how, t in a.links[:20]))
    if a.around:
        lines.append(f"The same names in anything at all: {len(a.around.acts)} acts"
                     + (" in the newest documents alone" if a.around.capped else "") + ".")
        lines += [f"By {key}: {_some(found, 20)}" for key, found in a.around.spread.items()]
    return "\n".join(lines)


def card(a: Answer, limit: int = 30) -> dict[str, Any]:
    """An answer for the reader's eye: the acts as rows, each with what the
    schema has it say of itself — planned, alleged — and the documents it
    opens."""
    stated = [key for key in a.spread if key not in ("type", "year")]
    return {
        "total": len(a.acts), "capped": a.capped, "notes": a.notes,
        "documents": len({asset for asset, _ in a.documents.values()}),
        "acts": [{
            "day": _day(act) if act.start else None, "what": act.what, "name": act.name,
            "says": [v for key in stated if (v := act.says.get(key)) and v not in (act.what, act.start)][:3],
            "who": {role: some for role, names in act.who.items() if (some := [n for n in names if n not in act.where])},
            "where": act.where[:3], "quote": act.quote,
            "documents": [{"asset": asset, "title": title} for asset, title in dict.fromkeys(
                a.documents[i] for i in act.annotations if i in a.documents)][:3],
        } for act in a.acts[:limit]],
    }
