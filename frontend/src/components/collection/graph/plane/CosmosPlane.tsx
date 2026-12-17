'use client';

/**
 * CosmosPlane — a Network laid out and drawn on the GPU (cosmos.gl).
 *
 * The plane owns exactly one thing: the cosmos `Graph` — its lifecycle, its
 * buffers, its camera. Everything it draws arrives as props already computed
 * (`channels.ts`), so what a node *looks like* is decided by the panel and
 * what it *is* by the Network; the plane only pushes buffers when their
 * identity changes.
 *
 * **Layers ride on top.** Children render inside the plane's box and read it
 * through `usePlane()`: the camera (`spaceToScreen`), the live positions, and a
 * `subscribe` that fires once per animation frame in which anything moved —
 * a simulation tick, a zoom, a drag, a transition. Labels are the first such
 * layer; a deck.gl overlay, a lasso, a minimap are the same contract.
 *
 * Transparent by construction: cosmos clears to alpha and paints its own
 * background on the div, which is left unset — so the plane can sit over a map
 * as well as on a panel.
 */
import React, {
  createContext, forwardRef, useContext, useEffect, useImperativeHandle, useMemo, useRef,
} from 'react';
import { Graph, type GraphConfig } from '@cosmos.gl/graph';
import { cn } from '@/lib/utils';
import { stackAt } from './declutter';
import type { Network } from './network';
import { positionsById, seedPositions } from './channels';
import type { Arrangement } from './arrange';

// ─── The contract layers read ───────────────────────────────────────────────

export interface PlaneView {
  /** The cosmos instance, for a layer that needs more than this view. Null
   *  until mounted. */
  readonly graph: Graph | null;
  readonly network: Network;
  /** Space → CSS pixels within the plane's box. */
  spaceToScreen(p: [number, number]): [number, number];
  /** Called once per frame in which anything on the plane moved. */
  subscribe(listener: () => void): () => void;
  /** Ask for nodes' live positions, as `owner`. cosmos tracks one set; the
   *  plane tracks the union of every owner's, so layers never drop each
   *  other's. An empty list releases the owner's. */
  track(owner: string, indices: readonly number[]): void;
}

const PlaneContext = createContext<PlaneView | null>(null);

export function usePlane(): PlaneView {
  const view = useContext(PlaneContext);
  if (!view) throw new Error('usePlane() outside a <CosmosPlane>');
  return view;
}

export interface PlaneHandle {
  readonly view: PlaneView;
  fit(duration?: number): void;
  /** Centre on a node and zoom in to it. */
  focus(index: number, duration?: number): void;
  /** Fit the given nodes into view. */
  frame(indices: number[], duration?: number): void;
  zoomBy(factor: number, duration?: number): void;
  /** Live positions, `[x0, y0, x1, y1, …]` in space units. */
  positions(): ArrayLike<number>;
  /** Every node whose disc is under a point on screen (client px), most
   *  frequent first — more than one is a pile to choose from. */
  stackAt(clientX: number, clientY: number): number[];
  /** Re-heat the layout. */
  reheat(alpha?: number): void;
  pause(): void;
  resume(): void;
  readonly running: boolean;
  /** How often the reader has moved the camera or a node themselves — a
   *  caller that frames more than once stops when it changes. */
  readonly moves: number;
}

export interface PlaneBuffers {
  colors: Float32Array;
  sizes: Float32Array;
  shapes: Float32Array;
  linkColors: Float32Array;
  linkWidths: Float32Array;
  linkArrows: boolean[];
  linkStrength: Float32Array;
}

export interface CosmosPlaneProps {
  network: Network;
  /** Where nodes were last seen, by id — what a freshly mounted plane starts
   *  from. Once mounted, a replacing network starts from the live layout of
   *  the one it replaces instead. Read only when `network` changes. */
  layout?: ReadonlyMap<string, [number, number]>;
  buffers: PlaneBuffers;
  /** 1 = present. Absent nodes leave the layout and fade out in place. */
  visible?: Uint8Array | null;
  /** What organises the plane — groups, time, place (`arrange.ts`). */
  arrangement?: Arrangement | null;
  /** Where a node new to the plane may start: tiers of ids whose last
   *  positions it takes (`collapse.inheritFrom`). */
  inherit?: (i: number) => string[][];
  /** Drawn under the graph, inside the plane's context — a map that follows
   *  the camera (`PlaneMap`). */
  backdrop?: React.ReactNode;
  /** Everything not listed greys out. Null clears. */
  highlight?: { points: number[]; links: number[] } | null;
  focused?: number | null;
  /** Ringed without greying anything else — what is being looked at in
   *  passing, like the pair the resolver is weighing. */
  outlined?: number[] | null;
  /** Theme-dependent knobs (rings, greyout). Merged over the plane's defaults. */
  config?: GraphConfig;
  /** Pull everything apart — more repulsion, longer links, less gravity —
   *  so a crowded hub opens up and its names can be read. 1 = as arranged. */
  spread?: number;
  /** False: the layout runs and layers read it, but the plane draws nothing
   *  and takes no input — another renderer shows the network (`TimeDeck`). */
  drawn?: boolean;
  /** The event says how — a shift-click adds to a selection. */
  onPointClick?: (index: number, event: MouseEvent) => void;
  onBackgroundClick?: () => void;
  onHover?: (index: number | null) => void;
  /** A network is leaving the plane — replaced, or the plane unmounting —
   *  and this is where its nodes ended up. What a reopened graph seeds from. */
  onLayout?: (network: Network, positions: ArrayLike<number>) => void;
  /** The layout started or came to rest. */
  onRunning?: (running: boolean) => void;
  className?: string;
  children?: React.ReactNode;
}

export const SPACE_SIZE = 4096;

/** The plane's own defaults — tuned for the large, sparse graphs runs produce. */
const BASE: GraphConfig = {
  backgroundColor: [0, 0, 0, 0],
  spaceSize: SPACE_SIZE,
  attribution: '',
  fitViewOnInit: false,
  rescalePositions: false,
  enableDrag: true,
  scalePointsOnZoom: true,
  scaleLinksOnZoom: false,
  curvedLinks: false,
  linkDefaultArrows: false,
  linkArrowsSizeScale: 0.75,
  linkVisibilityDistanceRange: [60, 260],
  linkVisibilityMinTransparency: 0.2,
  pointGreyoutOpacity: 0.12,
  linkGreyoutOpacity: 0.04,
  renderHoveredPointRing: true,
  hoveredPointCursor: 'pointer',
  simulationGravity: 0.2,
  simulationRepulsion: 0.8,
  simulationLinkSpring: 0.6,
  simulationLinkDistance: 6,
  simulationFriction: 0.86,
  simulationDecay: 4000,
  transitionDuration: 400,
};

/** The forces an arrangement may change, at the plane's own values — what a
 *  view that sets none of them runs with. */
const FREE_FORCES: GraphConfig = {
  simulationGravity: BASE.simulationGravity,
  simulationCenter: 0,
  simulationCluster: 0.1,
  simulationRepulsion: BASE.simulationRepulsion,
  simulationLinkSpring: BASE.simulationLinkSpring,
  simulationLinkDistance: BASE.simulationLinkDistance,
};

export const CosmosPlane = forwardRef<PlaneHandle, CosmosPlaneProps>(function CosmosPlane(
  {
    network, layout, buffers, visible, arrangement, inherit, backdrop, highlight, focused, outlined, config,
    spread = 1, drawn = true, onPointClick, onBackgroundClick, onHover, onLayout, onRunning, className, children,
  },
  ref,
) {
  const host = useRef<HTMLDivElement>(null);
  const graphRef = useRef<Graph | null>(null);
  const listeners = useRef(new Set<() => void>());
  const frameQueued = useRef(false);
  const running = useRef(false);

  // Handlers change every render; cosmos keeps the ones it was built with.
  const handlers = useRef({ onPointClick, onBackgroundClick, onHover, onLayout, onRunning });
  handlers.current = { onPointClick, onBackgroundClick, onHover, onLayout, onRunning };
  const setRunning = (r: boolean) => {
    running.current = r;
    handlers.current.onRunning?.(r);
  };

  // ── Whose camera it is ────────────────────────────────────────────────────
  // While a network grows the camera keeps all of it in view. The reader's
  // first move takes it over, and it is left alone while they look at
  // something — until they ask for the whole again, or the picture is new.
  const taken = useRef(false);
  const moves = useRef(0);
  const looking = useRef(false);
  looking.current = focused != null || !!highlight;
  /** How many nodes it framed last; 0 = what is drawn now it never did. */
  const framed = useRef(0);
  const framing = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const keepInView = () => {
    if (networkRef.current.size <= 1.25 * framed.current) return;
    // A moment later, when what came has found its first shape.
    framing.current ??= setTimeout(() => {
      framing.current = undefined;
      if (taken.current || (looking.current && framed.current)) return;
      framed.current = networkRef.current.size;
      graphRef.current?.fitView(700, 0.12);
    }, 900);
  };
  /** The reader holds the layout still: what arrives is placed, not stirred in. */
  const still = useRef(false);
  /** How hot the layout runs now. */
  const warmth = useRef(0);

  const networkRef = useRef(network);
  /** Where every node of the current network is — absent ones where they were
   *  when they left, so hiding a type never costs its nodes their place. */
  const stash = useRef<Float32Array | null>(null);
  const currentLayout = (graph: Graph): number[] => {
    const live = graph.getPointPositions();
    const kept = stash.current;
    if (kept) for (let k = 0; k < live.length; k++) if (!Number.isFinite(live[k])) live[k] = kept[k];
    return live;
  };
  /** Hand the current network's layout to whoever remembers it. */
  const retire = () => {
    const graph = graphRef.current;
    if (graph && networkRef.current.size > 0) {
      handlers.current.onLayout?.(networkRef.current, currentLayout(graph));
    }
  };

  /** Fan one notification per frame out to the layers, however many cosmos
   *  callbacks fired in it. */
  const moved = useRef(() => {
    if (frameQueued.current) return;
    frameQueued.current = true;
    requestAnimationFrame(() => {
      frameQueued.current = false;
      listeners.current.forEach((fn) => fn());
    });
  }).current;

  // ── Lifecycle ─────────────────────────────────────────────────────────────
  useEffect(() => {
    const div = host.current;
    if (!div) return;
    const graph = new Graph(div, {
      ...BASE,
      ...config,
      onPointClick: (i, _p, e) => handlers.current.onPointClick?.(i, e),
      onBackgroundClick: () => handlers.current.onBackgroundClick?.(),
      onPointMouseOver: (i) => handlers.current.onHover?.(i),
      onPointMouseOut: () => handlers.current.onHover?.(null),
      onSimulationStart: () => setRunning(true),
      onSimulationEnd: () => { warmth.current = 0; setRunning(false); moved(); },
      onSimulationPause: () => setRunning(false),
      onSimulationUnpause: () => setRunning(true),
      onSimulationTick: (alpha) => { warmth.current = alpha; moved(); },
      onZoom: (_e, byHand) => { if (byHand) { taken.current = true; moves.current++; } moved(); },
      onDrag: () => { taken.current = true; moves.current++; moved(); },
      onTransition: moved,
      onTransitionEnd: () => {
        // A position transition pauses the layout; pick it up where the
        // arrangement wanted it.
        if (afterTransition.current != null) graph.start(afterTransition.current);
        afterTransition.current = null;
        moved();
      },
    });
    graphRef.current = graph;
    return () => {
      // Before the network effect's own cleanup, which runs after this one on
      // unmount and would find the instance gone.
      retire();
      clearTimeout(framing.current);
      framing.current = undefined;
      graphRef.current = null;
      graph.destroy();
    };
    // The instance lives as long as the plane; config changes go through
    // setConfigPartial below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ── Data: a new network replaces everything ───────────────────────────────
  // What the instance holds, so the channel and visibility effects below — which
  // also fire in the commit that brought a new network — skip work the data
  // effect already did (and do not re-heat a layout it has just started).
  const appliedBuffers = useRef<PlaneBuffers | null>(null);
  const appliedVisible = useRef<Uint8Array | null | undefined>(undefined);
  const appliedArrangement = useRef<Arrangement | null | undefined>(undefined);
  const appliedKey = useRef<string | null>(null);
  const afterTransition = useRef<number | null>(null);

  /** Hand the plane an arrangement. Its forces always; its targets only when
   *  the view itself changed — then nodes travel there, the camera frames
   *  where they are going, and the layout resumes when they arrive. */
  const arrange = (graph: Graph, arr: Arrangement | null | undefined, heat: number, from?: Float32Array) => {
    appliedArrangement.current = arr;
    const n = networkRef.current.size;
    graph.setPointClusters(arr && arr.clusters.length === n ? arr.clusters : []);
    graph.setClusterPositions(arr?.clusterPositions ?? []);
    graph.setPointClusterStrength(arr && arr.strength.length === n ? arr.strength : new Float32Array(0));
    graph.setConfigPartial(spreadForces({ ...FREE_FORCES, ...arr?.forces }, spreadNow.current));
    const key = arr?.key ?? null;
    if (key !== appliedKey.current && arr?.targets && stash.current) {
      appliedKey.current = key;
      // Where nodes are now: the seed just handed over when the network is
      // new (the GPU may not hold it yet), else the live layout.
      const now = from ?? currentLayout(graph);
      const live = now.length === 2 * n ? Array.from(now) : Array.from(stash.current);
      const frame: number[] = [];
      for (let i = 0; i < n; i++) {
        const x = arr.targets[2 * i], y = arr.targets[2 * i + 1];
        if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
        live[2 * i] = x; live[2 * i + 1] = y;
        if (!visibleNow.current || visibleNow.current[i]) frame.push(x, y);
      }
      stash.current = Float32Array.from(live);
      graph.setPointPositions(applyVisibility(stash.current, visibleNow.current), true);
      afterTransition.current = arr.heat;
      graph.render(undefined, 900);
      if (frame.length) {
        taken.current = false;
        framed.current = n;
        graph.fitViewByPointPositions(frame, 900, 0.08);
      }
      return;
    }
    appliedKey.current = key;
    graph.render();
    if (!still.current) graph.start(heat);
  };
  const spreadNow = useRef(spread);
  spreadNow.current = spread;
  const visibleNow = useRef<Uint8Array | null>(null);
  visibleNow.current = visible ?? null;
  useEffect(() => {
    const graph = graphRef.current;
    if (!graph) return;
    // Start from where the outgoing network's nodes are now — a live run
    // replacing its graph keeps its shape — or, on a fresh plane, from what
    // the caller remembers.
    const outgoing = networkRef.current;
    const previous = outgoing !== network && outgoing.size > 0
      ? positionsById(outgoing, currentLayout(graph))
      : layout;
    networkRef.current = network;
    const seed = seedPositions(network, SPACE_SIZE, previous, previous ? inherit : undefined);
    // A node new to the plane under an unchanged view starts at its target —
    // a live run's new arrival lands on its place or its day, not at random.
    if (arrangement?.targets && arrangement.key === appliedKey.current) {
      for (let i = 0; i < network.size; i++) {
        if (previous?.has(network.id[i])) continue;
        const x = arrangement.targets[2 * i], y = arrangement.targets[2 * i + 1];
        if (Number.isFinite(x) && Number.isFinite(y)) { seed[2 * i] = x; seed[2 * i + 1] = y; }
      }
    }
    // The more of the layout is already known, the cooler it starts — but one
    // still finding its shape goes on finding it.
    let known = 0;
    if (previous) for (const id of network.id) if (previous.has(id)) known++;
    const share = network.size ? known / network.size : 0;
    const anew = share <= 0.3;
    const heat = Math.max(share > 0.8 ? 0.08 : anew ? 1 : 0.35, warmth.current);
    if (anew) { taken.current = false; framed.current = 0; }
    const links = new Float32Array(network.links * 2);
    for (let j = 0; j < network.links; j++) {
      links[2 * j] = network.source[j];
      links[2 * j + 1] = network.target[j];
    }
    stash.current = new Float32Array(seed);
    graph.setPointPositions(applyVisibility(stash.current, visible ?? null), true);
    graph.setLinks(links);
    pushBuffers(graph, buffers);
    appliedBuffers.current = buffers;
    appliedVisible.current = visible;
    graph.render(undefined, 0);
    arrange(graph, arrangement, heat, stash.current);
    keepInView();
    moved();
    return retire;
    // Buffers and visibility follow in their own effects; this one runs only
    // when the graph itself is new.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [network]);

  // ── Channels: repaint without touching the layout ─────────────────────────
  useEffect(() => {
    const graph = graphRef.current;
    if (!graph || appliedBuffers.current === buffers) return;
    pushBuffers(graph, buffers);
    appliedBuffers.current = buffers;
    graph.render();
  }, [buffers]);

  // ── Visibility: absent nodes leave the layout ─────────────────────────────
  useEffect(() => {
    const graph = graphRef.current;
    if (!graph || !stash.current || appliedVisible.current === visible) return;
    appliedVisible.current = visible;
    const live = graph.getPointPositions();
    // Remember where the present nodes are now, so a node brought back
    // returns to where it left rather than to where it started.
    for (let k = 0; k < live.length; k++) if (Number.isFinite(live[k])) stash.current[k] = live[k];
    graph.setPointPositions(applyVisibility(stash.current, visible ?? null), true);
    // Snapped: a position transition pauses the simulation until it ends, and
    // the neighbours of what left should settle into the gap at once.
    graph.render(undefined, 0);
    graph.start(0.15);
  }, [visible]);

  // ── Arrangement: a different view of the same network ─────────────────────
  useEffect(() => {
    const graph = graphRef.current;
    if (!graph || !stash.current || appliedArrangement.current === arrangement) return;
    still.current = false;
    arrange(graph, arrangement, arrangement?.heat ?? 0.3);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [arrangement]);

  // ── Spread: the same arrangement, pulled apart ────────────────────────────
  const appliedSpread = useRef(spread);
  useEffect(() => {
    const graph = graphRef.current;
    if (!graph || appliedSpread.current === spread) return;
    appliedSpread.current = spread;
    graph.setConfigPartial(spreadForces({ ...FREE_FORCES, ...appliedArrangement.current?.forces }, spread));
    graph.start(0.5);
  }, [spread]);

  // ── Highlight, focus, theme ───────────────────────────────────────────────
  useEffect(() => {
    graphRef.current?.setConfigPartial({
      highlightedPointIndices: highlight?.points,
      highlightedLinkIndices: highlight?.links,
      focusedPointIndex: focused ?? undefined,
      outlinedPointIndices: outlined?.length ? outlined : undefined,
    });
  }, [highlight, focused, outlined]);

  useEffect(() => {
    if (config) graphRef.current?.setConfigPartial(config);
  }, [config]);

  // ── What layers and the panel read ────────────────────────────────────────
  const trackers = useRef(new Map<string, readonly number[]>());
  const view = useMemo<PlaneView>(() => ({
    get graph() { return graphRef.current; },
    network,
    spaceToScreen: (p) => graphRef.current?.spaceToScreenPosition(p) ?? [NaN, NaN],
    subscribe: (fn) => {
      listeners.current.add(fn);
      return () => { listeners.current.delete(fn); };
    },
    track: (owner, indices) => {
      if (indices.length) trackers.current.set(owner, indices);
      else trackers.current.delete(owner);
      const all = new Set<number>();
      trackers.current.forEach((xs) => xs.forEach((i) => all.add(i)));
      graphRef.current?.trackPointPositionsByIndices([...all]);
    },
  }), [network]);

  useImperativeHandle(ref, () => ({
    view,
    fit: (d = 500) => {
      taken.current = false;
      framed.current = networkRef.current.size;
      graphRef.current?.fitView(d, 0.12);
    },
    focus: (i, d = 600) => {
      taken.current = true;
      graphRef.current?.zoomToPointByIndex(i, d, 4, false);
    },
    frame: (indices, d = 600) => {
      if (!indices.length) return;
      taken.current = true;
      graphRef.current?.fitViewByPointIndices(indices, d, 0.25);
    },
    zoomBy: (f, d = 250) => {
      const g = graphRef.current;
      if (!g) return;
      taken.current = true;
      g.setZoomLevel(g.getZoomLevel() * f, d);
    },
    positions: () => graphRef.current?.getPointPositions() ?? [],
    stackAt: (clientX, clientY) => {
      const g = graphRef.current, div = host.current;
      if (!g || !div) return [];
      const box = div.getBoundingClientRect();
      const at: [number, number] = [clientX - box.left, clientY - box.top];
      // cosmos finds the centres near the point; the discs decide.
      const reach = 40;
      const near = g.findPointsInRect([[at[0] - reach, at[1] - reach], [at[0] + reach, at[1] + reach]]);
      if (near.length < 2) return near;
      const pos = g.getPointPositions();
      return stackAt(at, near, (i) => {
        const x = pos[2 * i], y = pos[2 * i + 1];
        if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
        const [sx, sy] = g.spaceToScreenPosition([x, y]);
        return [sx, sy, g.spaceToScreenRadius(g.getPointRadiusByIndex(i) ?? 2)];
      }, (i) => -view.network.frequency[i], 1.5);
    },
    reheat: (alpha = 0.6) => { still.current = false; graphRef.current?.start(alpha); },
    pause: () => { still.current = true; graphRef.current?.pause(); },
    resume: () => { still.current = false; graphRef.current?.unpause(); },
    get running() { return running.current; },
    get moves() { return moves.current; },
  }), [view]);

  return (
    <div className={cn('relative overflow-hidden', className)}>
      {/* cosmos sizes its canvas to this box; an absolute fill keeps it from
          inheriting a collapsed height from a flex parent. */}
      <PlaneContext.Provider value={view}>
        {backdrop && <div className="pointer-events-none absolute inset-0">{backdrop}</div>}
        <div ref={host} className={cn('absolute inset-0', !drawn && 'pointer-events-none opacity-0')} />
        <div className="pointer-events-none absolute inset-0">{children}</div>
      </PlaneContext.Provider>
    </div>
  );
});

/** An arrangement's forces, pulled apart by `factor`: nodes push harder and
 *  sit further along their links, and gravity lets go — a hub's spokes
 *  lengthen until its names clear each other. What holds a node to its
 *  group, day or place (the cluster force) is left as it is, so the shape of
 *  the view survives the spreading. */
function spreadForces(forces: GraphConfig, factor: number): GraphConfig {
  if (factor === 1) return forces;
  return {
    ...forces,
    simulationRepulsion: (forces.simulationRepulsion ?? 0) * factor,
    simulationLinkDistance: (forces.simulationLinkDistance ?? 1) * factor * 1.5,
    simulationGravity: (forces.simulationGravity ?? 0) / factor,
  };
}

function pushBuffers(graph: Graph, b: PlaneBuffers) {
  graph.setPointColors(b.colors);
  graph.setPointSizes(b.sizes);
  graph.setPointShapes(b.shapes);
  graph.setLinkColors(b.linkColors);
  graph.setLinkWidths(b.linkWidths);
  graph.setLinkArrows(b.linkArrows);
  graph.setLinkStrength(b.linkStrength);
}

/** Positions with absent nodes set to NaN — cosmos's own "not here". */
function applyVisibility(positions: Float32Array, visible: Uint8Array | null): Float32Array {
  const out = new Float32Array(positions.length);
  for (let i = 0; i < out.length / 2; i++) {
    const shown = !visible || visible[i] === 1;
    out[2 * i] = shown ? positions[2 * i] : NaN;
    out[2 * i + 1] = shown ? positions[2 * i + 1] : NaN;
  }
  return out;
}
