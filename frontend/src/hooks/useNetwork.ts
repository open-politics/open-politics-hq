'use client';

/**
 * useNetwork — one run's graph from the network stream, decoded for the GPU.
 *
 * The stream (`routes/network.py`) sends `frame → part… → ready`: the graph in
 * parts as the run is read, the newest results first. Then the same again
 * whenever the run commits, and a `deadline` after half an hour. This hook:
 *
 * - adds the parts up (`plane/network.Growing`) and shows the graph while it
 *   grows: the first part at once, then whenever a quarter more of the run is
 *   in, as far as drawing leaves time for the rest of the page;
 * - says how far it is, in results read of those the query reads at all;
 * - never goes back: a whole graph stays until the next one is whole, a
 *   growing one until there is more of it, an earlier query's (`stale`) until
 *   there is something of the new one;
 * - remembers the last few per query, so reopening a panel paints immediately;
 * - reconnects after `deadline` or when it is cut off, with backoff, for as
 *   long as it is mounted: the parts come again from the first, so it goes on
 *   where it was, and says so only if that does not help. What the server
 *   could not build it says at once, and waits to be asked again.
 */
import { useEffect, useRef, useState } from 'react';
import { connectSSE } from '@/lib/sse';
import { Pace } from '@/lib/pace';
import type { MergeMap } from '@/client';
import { Growing, type Network } from '@/components/collection/graph/plane/network';

export interface UseNetworkParams {
  infospaceId: number;
  runId: number;
  q?: string | null;
  maxNodes?: number | null;
  mergeMaps?: MergeMap[];
  enabled?: boolean;
}

export type NetworkStatus = 'loading' | 'ready' | 'live' | 'error';

export interface NetworkFrame {
  run: { id: number; status: string; live: boolean; progress: [number, number] };
  totals: { annotations: number; failed: number; assets: number };
  watermark: number;
  /** What else the graph follows from: the query, the aliases, the grant. */
  basis: string;
  /** What of the query was not understood. */
  notes?: string[];
}

/** A graph on its way: how many of the run's results are in, of how many, and
 *  the milliseconds it has left once that can be told. */
export interface NetworkProgress { read: number; total: number; left: number | null }

/** A graph on screen, what it answers, and whether it is all of it. */
interface Shown { key: string; network: Network; frame: NetworkFrame | null; whole: boolean }

export interface UseNetworkResult {
  network: Network | null;
  frame: NetworkFrame | null;
  status: NetworkStatus;
  /** Null when nothing is on its way. */
  progress: NetworkProgress | null;
  error: string | null;
  /** The graph on screen answers an earlier query; the new one is on its way. */
  stale: boolean;
  /** The graph on screen is all there is to its query. */
  whole: boolean;
  /** Names the whole graph on screen; null while there is none. */
  version: string | null;
  /** Key of the graph on screen — what positions are remembered under. */
  shownKey: string | null;
  refresh: () => void;
}

const BACKOFF = [1000, 2000, 5000, 10000, 30000];
const REMEMBERED = new Map<string, Shown>();
const MAX_REMEMBERED = 4;
/** A growing graph is drawn again once this much more of the run is in: less
 *  would not show, and the larger it is the longer a drawing takes. */
const STEP = 1.25;
/** Between two drawings: a moment, and four times what the last one took — so
 *  drawing never has more than a fifth of the time. */
const rest = (cost: number) => Math.max(1000, 4 * cost);

function remember(value: Shown) {
  REMEMBERED.delete(value.key);
  REMEMBERED.set(value.key, value);
  while (REMEMBERED.size > MAX_REMEMBERED) REMEMBERED.delete(REMEMBERED.keys().next().value!);
}

export function useNetwork({
  infospaceId, runId, q, maxNodes, mergeMaps, enabled = true,
}: UseNetworkParams): UseNetworkResult {
  const body = { q: q || null, max_nodes: maxNodes ?? null, merge_maps: mergeMaps ?? [], follow: true };
  const bodyKey = JSON.stringify(body);
  const key = `${infospaceId}:${runId}:${bodyKey}`;

  const [shown, setShown] = useState<Shown | null>(() => REMEMBERED.get(key) ?? null);
  const [frame, setFrame] = useState<NetworkFrame | null>(null);
  const [status, setStatus] = useState<NetworkStatus>('loading');
  const [progress, setProgress] = useState<NetworkProgress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [generation, setGeneration] = useState(0);
  const live = useRef(key);
  live.current = key;
  // This panel's own, as last put on screen: two panels may read one graph.
  const screen = useRef(shown);

  // What the last drawing took, from adding the parts up to the plane having
  // them: everything below this hook has run by the time its effect does.
  const drawing = useRef<{ since: number | null; due: number }>({ since: null, due: 0 });
  useEffect(() => {
    const { since } = drawing.current;
    if (since == null) return;
    const now = performance.now();
    drawing.current = { since: null, due: now + rest(now - since) };
  }, [shown]);

  useEffect(() => {
    if (!enabled || !infospaceId || !runId) return;
    const put = (next: Shown) => { screen.current = next; setShown(next); };
    /** What is on screen of this very graph. */
    const held = () => (screen.current?.key === key ? screen.current : null);
    const hit = REMEMBERED.get(key);
    if (hit) put(hit);
    setProgress(null);
    drawing.current.due = 0;
    const controller = new AbortController();
    // How often it was cut off in a row without getting any further than this.
    let attempt = 0;
    let furthest = hit && !hit.whole ? hit.network.read : 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let draw: ReturnType<typeof setTimeout> | undefined;
    let tell: ReturnType<typeof setTimeout> | undefined;

    const open = async () => {
      if (controller.signal.aborted) return;
      setStatus(held()?.whole ? 'ready' : 'loading');
      setError(null);
      // How the stream ended, once it has: cut off, until it said it was done.
      let end = 'cut off' as 'cut off' | 'said all' | 'deadline';
      let coming: NetworkFrame | null = null;
      let growing = new Growing();
      let pace = new Pace();
      let reach: NetworkProgress = { read: 0, total: 0, left: null };

      const show = (whole: boolean) => {
        clearTimeout(draw);
        draw = undefined;
        const now = held();
        // Drawn already, when the last part brought nothing.
        const same = now?.frame === coming && now?.network.read === growing.read;
        if (!same) drawing.current.since = performance.now();
        const next = { key, network: now && same ? now.network : growing.network(), frame: coming, whole };
        remember(next);
        put(next);
        if (!whole) say();
      };
      /** Draw what is in, once that is a step further and it is time to. */
      const grown = () => {
        const now = held();
        if (!growing.size || (now && (now.whole || growing.read < STEP * now.network.read))) return;
        draw ??= setTimeout(() => show(false), Math.max(0, drawing.current.due - performance.now()));
      };
      /** Say how far it is, never less than it has been. */
      const say = () => {
        clearTimeout(tell);
        tell = undefined;
        setProgress({ ...reach, read: Math.max(reach.read, furthest) });
      };
      /** Of many parts at once, only the last is told. A narrowed graph reads
       *  fewer results than the run has: the reading says how many. */
      const reached = ({ read, of, ms }: { read: number; of?: number | null; ms: number }) => {
        if (read > furthest) { furthest = read; attempt = 0; }
        const total = of ?? coming?.totals.annotations ?? 0;
        reach = { read, total, left: pace.left(read, total, ms) };
        tell ??= setTimeout(say, 100);
      };

      try {
        await connectSSE({
          url: `/api/v1/infospaces/${infospaceId}/runs/${runId}/network`,
          method: 'POST',
          body: JSON.parse(bodyKey),
          signal: controller.signal,
          onEvent: (event) => {
            let data: any;
            try { data = JSON.parse(event.data); } catch { return; }
            if (live.current !== key) return;
            switch (event.type) {
              case 'frame':
                end = 'cut off';
                coming = data;
                growing = new Growing();
                pace = new Pace();
                setFrame(data);
                reached({ read: 0, ms: 0 });
                break;
              case 'part':
                growing.add(data);
                reached(data.meta);
                grown();
                break;
              case 'building':
                reached(data.meta);
                break;
              case 'ready': {
                end = 'said all';
                attempt = furthest = 0;
                const now = held();
                const known = now?.whole && now.frame?.watermark === coming?.watermark && now.frame?.basis === coming?.basis;
                if (!known) show(true);
                growing = new Growing();
                clearTimeout(tell);
                tell = undefined;
                setProgress(null);
                setStatus('live');
                break;
              }
              case 'deadline':
                end = 'deadline';
                break;
              case 'error':
                end = 'said all';
                setStatus('error');
                setError(data?.detail ?? 'The graph could not be built');
                break;
            }
          },
        });
        // The run can no longer change, or the graph cannot be built.
        if (end === 'said all') {
          setStatus((s) => (s === 'live' ? 'ready' : s));
          return;
        }
        if (end === 'cut off') throw new Error('the connection was lost');
      } catch (err) {
        if (controller.signal.aborted) return;
        if (attempt) {
          setStatus('error');
          setError(err instanceof Error ? err.message : String(err));
        }
      }
      if (controller.signal.aborted) return;
      retry = setTimeout(open, BACKOFF[Math.min(attempt++, BACKOFF.length - 1)]);
    };

    open();
    return () => {
      controller.abort();
      for (const timer of [retry, draw, tell]) clearTimeout(timer);
    };
  }, [enabled, infospaceId, runId, key, bodyKey, generation]);

  return {
    network: shown?.network ?? null,
    frame: frame ?? shown?.frame ?? null,
    status,
    progress,
    error,
    stale: !!shown && shown.key !== key,
    whole: !!shown?.whole,
    version: shown?.whole ? `${shown.key}@${shown.frame?.watermark}:${shown.frame?.basis}` : null,
    shownKey: shown?.key ?? null,
    refresh: () => setGeneration((g) => g + 1),
  };
}
