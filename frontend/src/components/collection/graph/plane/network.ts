/**
 * Network — a run's graph as typed arrays, indexed by position.
 *
 * The wire (`backend graph/network.py`) ships columns: one list per channel,
 * small integers where a string repeats — whole, or in parts that add up
 * (`Growing`). This decodes them into the shape the GPU and every layer above
 * it read — a node IS its index, so colours, sizes, positions, clusters and
 * selections are all parallel arrays and no layer ever walks objects.
 *
 *   node i     id[i] · name[i] · type[i] → types · kind[i] · frequency[i] …
 *   link j     source[j] → target[j] · linkKind[j] · predicate[j] · weight[j]
 *   adjacency  CSR: the links touching node i, and the node at their far end
 *   provenance CSR: the annotations that produced node i, and their assets
 *   places     CSR: node i's geocoded place claims — coordinate, rung, interval
 *
 * Pure and framework-free, so it is tested on its own and any renderer —
 * cosmos today, deck.gl beside it — reads the same thing.
 */

/** A part of a network. Rows sent before come first, under the numbers they
 *  have (`again`); the rest are new and take the next. */
export interface NetworkWire {
  /** A network of its own, in place of whatever came before. */
  first: boolean;
  nodes: {
    again: number[];
    id: string[];
    name: string[];
    type: number[];
    kind: number[];
    frequency: number[];
    size: (number | null)[];
    t0: (string | null)[];
    t1: (string | null)[];
    ann: { offsets: number[]; ids: number[] };
    places: {
      offsets: number[];
      coord: number[];
      rung: number[];
      from: (string | null)[];
      to: (string | null)[];
      end: number[];
    };
  };
  edges: {
    again: number[];
    source: number[];
    target: number[];
    kind: number[];
    predicate: number[];
    weight: number[];
  };
  /** Strings and coordinates not sent before. */
  vocab: {
    type: string[];
    edge_kind: string[];
    predicate: string[];
    node_kind: string[];
    rung: string[];
    /** `[lat, lon, name]` — the coordinates place claims index into. */
    coord: [number, number, string][];
  };
  /** Each annotation's asset, and that asset's own timestamp (epoch s). */
  assets: { annotation: number[]; asset: number[]; time: (number | null)[] };
  dropped_edges: number;
  /** `read`: how many of the run's annotations are in, newest first; `of`:
   *  of how many, once the reading can say. */
  meta: { read: number; of?: number | null; ms: number; capped: boolean };
}

export type NodeKind = 'entity' | 'occurrence';
export type PlaceRung = 'row' | 'attribute' | 'doc' | 'asset' | 'canon';
const ENDS = [null, 'from', 'to'] as const;

export interface Network {
  /** Node count. */
  readonly size: number;
  /** Link count. */
  readonly links: number;

  readonly id: string[];
  readonly name: string[];
  readonly index: ReadonlyMap<string, number>;
  readonly type: Uint16Array;
  readonly types: string[];
  readonly kind: Uint8Array;
  readonly kinds: NodeKind[];
  readonly frequency: Float32Array;
  /** The engine's size channel, NaN where it decided none. */
  readonly sizeHint: Float32Array;
  /** How many nodes each node stands for: 1, or a collapsed group's size
   *  (`collapse.ts`). */
  readonly members: Uint32Array;
  readonly t0: (string | null)[];
  readonly t1: (string | null)[];

  readonly source: Uint32Array;
  readonly target: Uint32Array;
  readonly linkKind: Uint8Array;
  readonly linkKinds: string[];
  readonly predicate: Uint16Array;
  readonly predicates: string[];
  readonly weight: Float32Array;

  /** CSR adjacency: links of node i are `adjLinks[adjOffsets[i] .. adjOffsets[i+1])`,
   *  and `adjNodes` holds the node at each link's far end. */
  readonly adjOffsets: Uint32Array;
  readonly adjLinks: Uint32Array;
  readonly adjNodes: Uint32Array;

  /** CSR provenance: annotations of node i are `annIds[annOffsets[i] .. annOffsets[i+1])`. */
  readonly annOffsets: Uint32Array;
  readonly annIds: Int32Array;
  /** annotation id → asset id. */
  readonly assetOf: ReadonlyMap<number, number>;
  /** asset id → its own timestamp (ms), where it has one. */
  readonly assetTime: ReadonlyMap<number, number>;

  /** CSR places: claims of node i are `placeOffsets[i] .. placeOffsets[i+1]`;
   *  each indexes `coords` (`[lat, lon]` pairs) and `coordNames`. */
  readonly placeOffsets: Uint32Array;
  readonly placeCoord: Uint32Array;
  readonly placeRung: Uint8Array;
  readonly placeFrom: (string | null)[];
  readonly placeTo: (string | null)[];
  readonly placeEnd: Uint8Array;
  readonly rungs: PlaceRung[];
  readonly coords: Float32Array;
  readonly coordNames: string[];

  readonly droppedEdges: number;
  readonly capped: boolean;
  /** How many of the run's annotations are in it. */
  readonly read: number;
  readonly buildMs: number;
}

const nan = (v: number | null | undefined) => (v == null ? NaN : v);

/** Everything a Network is given; the rest — size, id index, adjacency — is
 *  derived by `assemble`. */
export type NetworkParts = Omit<Network, 'size' | 'links' | 'index' | 'adjOffsets' | 'adjLinks' | 'adjNodes'>;

/** Parts → Network: the id index and the CSR adjacency, each link listed
 *  under both of its ends. Shared by the decoder and by derived views. */
export function assemble(parts: NetworkParts): Network {
  const n = parts.id.length;
  const m = parts.source.length;
  const { source, target } = parts;
  const index = new Map<string, number>();
  parts.id.forEach((id, i) => index.set(id, i));

  const adjOffsets = new Uint32Array(n + 1);
  for (let j = 0; j < m; j++) {
    adjOffsets[source[j] + 1]++;
    adjOffsets[target[j] + 1]++;
  }
  for (let i = 0; i < n; i++) adjOffsets[i + 1] += adjOffsets[i];
  const fill = adjOffsets.slice(0, n);
  const adjLinks = new Uint32Array(2 * m);
  const adjNodes = new Uint32Array(2 * m);
  for (let j = 0; j < m; j++) {
    const s = source[j], t = target[j];
    adjLinks[fill[s]] = j; adjNodes[fill[s]++] = t;
    adjLinks[fill[t]] = j; adjNodes[fill[t]++] = s;
  }
  return { ...parts, size: n, links: m, index, adjOffsets, adjLinks, adjNodes };
}

/** Rows into a column: those sent before in their place, the rest at the end. */
function put<T>(column: T[], again: readonly number[], rows: readonly T[]) {
  for (let r = 0; r < again.length; r++) column[again[r]] = rows[r];
  for (let r = again.length; r < rows.length; r++) column.push(rows[r]);
}

function append<T>(list: T[], more: readonly T[]) {
  for (const x of more) list.push(x);
}

/**
 * Growing — a network while its parts arrive.
 *
 * Only lists: what each row says was decided before it was sent. `network()` is
 * the graph so far, a value of its own that later parts do not touch — and the
 * same one, row for row, as if it had come whole.
 */
export class Growing {
  /** How many of the run's annotations are in. */
  read = 0;
  private id: string[] = [];
  private name: string[] = [];
  private type: number[] = [];
  private kind: number[] = [];
  private frequency: number[] = [];
  private sizeHint: (number | null)[] = [];
  private t0: (string | null)[] = [];
  private t1: (string | null)[] = [];
  /** Annotation by annotation, the node it is behind. */
  private annNode: number[] = [];
  private annId: number[] = [];
  /** Place claims as they came; a node's are `placeAt[i] .. placeTo[i])`. */
  private claims = { coord: [] as number[], rung: [] as number[], from: [] as (string | null)[], to: [] as (string | null)[], end: [] as number[] };
  private placeAt: number[] = [];
  private placeTo: number[] = [];

  private source: number[] = [];
  private target: number[] = [];
  private linkKind: number[] = [];
  private predicate: number[] = [];
  private weight: number[] = [];

  private vocab: NetworkWire['vocab'] = { type: [], edge_kind: [], predicate: [], node_kind: [], rung: [], coord: [] };
  private assetOf = new Map<number, number>();
  private assetTime = new Map<number, number>();
  private droppedEdges = 0;
  private meta: NetworkWire['meta'] = { read: 0, ms: 0, capped: false };

  /** Nodes so far. */
  get size(): number { return this.id.length; }

  add(w: NetworkWire): void {
    if (w.first) Object.assign(this, new Growing());
    const { nodes, edges, vocab } = w;
    const before = this.id.length;

    put(this.id, nodes.again, nodes.id);
    put(this.name, nodes.again, nodes.name);
    put(this.type, nodes.again, nodes.type);
    put(this.kind, nodes.again, nodes.kind);
    put(this.frequency, nodes.again, nodes.frequency);
    put(this.sizeHint, nodes.again, nodes.size);
    put(this.t0, nodes.again, nodes.t0);
    put(this.t1, nodes.again, nodes.t1);

    const { ann, places } = nodes;
    const claimed = this.claims.coord.length;
    for (let r = 0; r < nodes.id.length; r++) {
      const i = r < nodes.again.length ? nodes.again[r] : before + r - nodes.again.length;
      // A row brings the annotations new to it, and its places as they are now.
      for (let k = ann.offsets[r]; k < ann.offsets[r + 1]; k++) { this.annNode.push(i); this.annId.push(ann.ids[k]); }
      this.placeAt[i] = claimed + places.offsets[r];
      this.placeTo[i] = claimed + places.offsets[r + 1];
    }
    append(this.claims.coord, places.coord);
    append(this.claims.rung, places.rung);
    append(this.claims.from, places.from);
    append(this.claims.to, places.to);
    append(this.claims.end, places.end);

    put(this.source, edges.again, edges.source);
    put(this.target, edges.again, edges.target);
    put(this.linkKind, edges.again, edges.kind);
    put(this.predicate, edges.again, edges.predicate);
    put(this.weight, edges.again, edges.weight);

    append(this.vocab.type, vocab.type);
    append(this.vocab.edge_kind, vocab.edge_kind);
    append(this.vocab.predicate, vocab.predicate);
    append(this.vocab.rung, vocab.rung);
    append(this.vocab.coord, vocab.coord);
    this.vocab.node_kind = vocab.node_kind;
    w.assets.annotation.forEach((a, k) => {
      const asset = w.assets.asset[k];
      this.assetOf.set(a, asset);
      const t = w.assets.time[k];
      if (t != null) this.assetTime.set(asset, t * 1000);
    });
    this.droppedEdges += w.dropped_edges;
    this.meta = w.meta;
    this.read = w.meta.read;
  }

  network(): Network {
    const n = this.id.length;
    const { vocab, claims } = this;

    const annOffsets = new Uint32Array(n + 1);
    for (const i of this.annNode) annOffsets[i + 1]++;
    for (let i = 0; i < n; i++) annOffsets[i + 1] += annOffsets[i];
    const fill = annOffsets.slice(0, n);
    const annIds = new Int32Array(this.annId.length);
    for (let k = 0; k < annIds.length; k++) annIds[fill[this.annNode[k]]++] = this.annId[k];

    const placeOffsets = new Uint32Array(n + 1);
    for (let i = 0; i < n; i++) placeOffsets[i + 1] = placeOffsets[i] + this.placeTo[i] - this.placeAt[i];
    const held = placeOffsets[n];
    const placeCoord = new Uint32Array(held), placeRung = new Uint8Array(held), placeEnd = new Uint8Array(held);
    const placeFrom: (string | null)[] = new Array(held), placeTo: (string | null)[] = new Array(held);
    for (let i = 0, p = 0; i < n; i++) {
      for (let k = this.placeAt[i]; k < this.placeTo[i]; k++, p++) {
        placeCoord[p] = claims.coord[k]; placeRung[p] = claims.rung[k]; placeEnd[p] = claims.end[k];
        placeFrom[p] = claims.from[k]; placeTo[p] = claims.to[k];
      }
    }
    const coords = new Float32Array(vocab.coord.length * 2);
    vocab.coord.forEach(([lat, lon], c) => { coords[2 * c] = lat; coords[2 * c + 1] = lon; });

    return assemble({
      id: this.id.slice(),
      name: this.name.slice(),
      type: Uint16Array.from(this.type),
      types: vocab.type.slice(),
      kind: Uint8Array.from(this.kind),
      kinds: vocab.node_kind as NodeKind[],
      frequency: Float32Array.from(this.frequency),
      sizeHint: Float32Array.from(this.sizeHint, nan),
      members: new Uint32Array(n).fill(1),
      t0: this.t0.slice(),
      t1: this.t1.slice(),
      source: Uint32Array.from(this.source),
      target: Uint32Array.from(this.target),
      linkKind: Uint8Array.from(this.linkKind),
      linkKinds: vocab.edge_kind.slice(),
      predicate: Uint16Array.from(this.predicate),
      predicates: vocab.predicate.slice(),
      weight: Float32Array.from(this.weight),
      annOffsets,
      annIds,
      assetOf: new Map(this.assetOf),
      assetTime: new Map(this.assetTime),
      placeOffsets, placeCoord, placeRung, placeFrom, placeTo, placeEnd,
      rungs: vocab.rung.slice() as PlaceRung[],
      coords,
      coordNames: vocab.coord.map((c) => c[2]),
      droppedEdges: this.droppedEdges,
      capped: this.meta.capped,
      read: this.read,
      buildMs: this.meta.ms,
    });
  }
}

/** A network that comes whole. */
export function decodeNetwork(w: NetworkWire): Network {
  const growing = new Growing();
  growing.add(w);
  return growing.network();
}

// ─── Reading a network ───────────────────────────────────────────────────────

export function degree(net: Network, i: number): number {
  return net.adjOffsets[i + 1] - net.adjOffsets[i];
}

/** Distinct neighbours of node i. */
export function neighbours(net: Network, i: number): number[] {
  const out = new Set<number>();
  for (let k = net.adjOffsets[i]; k < net.adjOffsets[i + 1]; k++) out.add(net.adjNodes[k]);
  out.delete(i);
  return [...out];
}

/** Links touching any of the given nodes. */
export function linksOf(net: Network, nodes: Iterable<number>): number[] {
  const out = new Set<number>();
  for (const i of nodes) {
    for (let k = net.adjOffsets[i]; k < net.adjOffsets[i + 1]; k++) out.add(net.adjLinks[k]);
  }
  return [...out];
}

/** The annotations behind a set of nodes, deduplicated. */
export function annotationsOf(net: Network, nodes: Iterable<number>): number[] {
  const out = new Set<number>();
  for (const i of nodes) {
    for (let k = net.annOffsets[i]; k < net.annOffsets[i + 1]; k++) out.add(net.annIds[k]);
  }
  return [...out];
}

/** Node i's place claims, in the shape the place ladder reads
 *  (`forcegraph/anchors.pickPlace`). `coord` is the index into `net.coords`,
 *  so claims about the same spot can be grouped without comparing floats. */
export function placesOf(net: Network, i: number) {
  const out: Array<{
    place: string; lat: number; lon: number; coord: number;
    source: PlaceRung; from: string | null; to: string | null; end: 'from' | 'to' | null;
  }> = [];
  for (let k = net.placeOffsets[i]; k < net.placeOffsets[i + 1]; k++) {
    const c = net.placeCoord[k];
    out.push({
      place: net.coordNames[c], lat: net.coords[2 * c], lon: net.coords[2 * c + 1], coord: c,
      source: net.rungs[net.placeRung[k]], from: net.placeFrom[k], to: net.placeTo[k],
      end: ENDS[net.placeEnd[k]] ?? null,
    });
  }
  return out;
}

/** The earliest own timestamp among the assets behind node i, in ms — when
 *  the node was first *published*, as opposed to when it was said to happen. */
export function publishedAt(net: Network, i: number): number {
  let best = NaN;
  for (let k = net.annOffsets[i]; k < net.annOffsets[i + 1]; k++) {
    const asset = net.assetOf.get(net.annIds[k]);
    const t = asset == null ? undefined : net.assetTime.get(asset);
    if (t != null && !(t >= best)) best = t;
  }
  return best;
}

/** How many distinct assets each node's annotations come from. */
export function assetCount(net: Network, i: number): number {
  const seen = new Set<number>();
  for (let k = net.annOffsets[i]; k < net.annOffsets[i + 1]; k++) {
    const a = net.assetOf.get(net.annIds[k]);
    if (a != null) seen.add(a);
  }
  return seen.size;
}

/** Node count per type index, for legends. */
export function typeCounts(net: Network): Uint32Array {
  const out = new Uint32Array(net.types.length);
  for (let i = 0; i < net.size; i++) out[net.type[i]]++;
  return out;
}

/** Case-insensitive name search, entities before occurrences, then by
 *  frequency — what a search box offers first. */
export function findNodes(net: Network, term: string, limit = 8): number[] {
  const q = term.trim().toLowerCase();
  if (!q) return [];
  const hits: number[] = [];
  for (let i = 0; i < net.size; i++) {
    if (net.name[i].toLowerCase().includes(q)) hits.push(i);
  }
  const starts = (i: number) => (net.name[i].toLowerCase().startsWith(q) ? 0 : 1);
  hits.sort((a, b) =>
    starts(a) - starts(b) || net.kind[a] - net.kind[b] || net.frequency[b] - net.frequency[a]);
  return hits.slice(0, limit);
}
