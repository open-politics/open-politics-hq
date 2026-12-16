/**
 * SSE transport primitive.
 *
 * One function: connectSSE. Handles auth headers, fetch + ReadableStream,
 * SSE frame parsing (frameReader splits the stream into frames, then the
 * id/event/data fields of each), and AbortSignal cleanup.
 *
 * Does NOT reconnect — callers own that policy (useStream adds backoff,
 * usePhasedQuery doesn't reconnect at all). This keeps the transport
 * layer honest: it connects, delivers events, and exits.
 *
 * Extracted from useIntelligenceChat.tsx to eliminate SSE duplication
 * across hooks.
 */

import { OpenAPI } from '@/client/core/OpenAPI';
import { AUTH_HEADER, authHeaders } from '@/lib/authHeaders';

export interface SSEEvent {
  id?: string;
  type: string;
  data: string;
}

export interface SSEOptions {
  url: string;
  method?: 'GET' | 'POST';
  body?: unknown;
  headers?: Record<string, string>;
  lastEventId?: string;
  signal?: AbortSignal;
  onEvent: (event: SSEEvent) => void;
  /** The server answered and the stream is open. */
  onOpen?: () => void;
  onError?: (err: Error) => void;
  onDone?: () => void;
}

/**
 * Resolve auth headers from the OpenAPI config, matching the pattern
 * used across the app (OpenAPI.HEADERS resolver → localStorage fallback).
 */
export async function resolveAuthHeaders(): Promise<Record<string, string>> {
  const headers: Record<string, string> = {};
  try {
    const maybeHeaders = OpenAPI.HEADERS as any;
    const resolved = typeof maybeHeaders === 'function'
      ? await maybeHeaders({} as any)
      : maybeHeaders;
    if (resolved && typeof resolved === 'object') {
      Object.assign(headers, resolved);
    }
    if (!headers[AUTH_HEADER] && typeof window !== 'undefined') {
      const token = localStorage.getItem('access_token');
      if (token) Object.assign(headers, authHeaders(token));
    }
  } catch { /* resolver failed, proceed without */ }
  return headers;
}

/**
 * Split an SSE stream into its frames, however the bytes were chunked.
 *
 * Feed it decoded text as it arrives; it calls back once per complete frame —
 * the text between two blank lines. The pieces of a frame are kept apart
 * until its blank line arrives and joined once, so a frame costs its own
 * length. A run's network is one frame of tens of megabytes arriving in
 * thousands of chunks: appended to one string that was split again on every
 * chunk, it cost the square of that — seconds of main thread at 10 MB, a
 * minute and more at 40.
 */
export function frameReader(onFrame: (frame: string) => void): (decoded: string) => void {
  // The pieces of the frame being read, and a newline held back from the last
  // chunk: the blank line that ends a frame may straddle two chunks.
  let parts: string[] = [];
  let held = '';
  return (decoded) => {
    const text = held + decoded;
    let from = 0;
    let at: number;
    while ((at = text.indexOf('\n\n', from)) !== -1) {
      parts.push(text.slice(from, at));
      const frame = parts.length === 1 ? parts[0] : parts.join('');
      parts = [];
      if (frame.trim()) onFrame(frame);
      from = at + 2;
    }
    held = text.endsWith('\n') && from < text.length ? '\n' : '';
    const rest = text.slice(from, text.length - held.length);
    if (rest) parts.push(rest);
  };
}

/**
 * Open an SSE connection, parse frames, deliver events via callback.
 *
 * Resolves when the stream ends naturally. Rejects on network error.
 * Swallows AbortError (normal cleanup).
 */
export async function connectSSE(options: SSEOptions): Promise<void> {
  const {
    url,
    method = 'GET',
    body,
    headers: extraHeaders,
    lastEventId,
    signal,
    onEvent,
    onError,
    onDone,
  } = options;

  const authHeaders = await resolveAuthHeaders();
  const headers: Record<string, string> = {
    Accept: 'text/event-stream',
    ...authHeaders,
    ...extraHeaders,
  };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  if (lastEventId) {
    headers['Last-Event-ID'] = lastEventId;
  }

  let resp: Response;
  try {
    resp = await fetch(url, {
      method,
      headers,
      credentials: 'include',
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') return;
    const error = err instanceof Error ? err : new Error(String(err));
    onError?.(error);
    throw error;
  }

  if (!resp.ok || !resp.body) {
    const error = Object.assign(new Error(`SSE connection failed: ${resp.status}`), { status: resp.status });
    onError?.(error);
    throw error;
  }
  options.onOpen?.();

  // eslint-disable-next-line no-console
  console.log('[sse] connected', url, 'headers:', {
    contentType: resp.headers.get('content-type'),
    transferEncoding: resp.headers.get('transfer-encoding'),
    contentEncoding: resp.headers.get('content-encoding'),
  });

  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let chunkCount = 0;

  const feed = frameReader((frame) => {
    let eventType = 'message';
    let eventData = '';
    let eventId: string | undefined;

    for (const line of frame.split('\n')) {
      if (line.startsWith('event: ')) {
        eventType = line.slice(7).trim();
      } else if (line.startsWith('data: ')) {
        eventData += (eventData ? '\n' : '') + line.slice(6);
      } else if (line.startsWith('id: ')) {
        eventId = line.slice(4).trim();
      }
      // Lines starting with ':' are comments (keepalive), ignored
    }

    if (eventType || eventData) {
      onEvent({ id: eventId, type: eventType, data: eventData });
    }
  });

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        // eslint-disable-next-line no-console
        console.log('[sse] reader done', url, 'total chunks:', chunkCount);
        break;
      }
      chunkCount += 1;
      feed(decoder.decode(value, { stream: true }));
    }
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') return;
    const error = err instanceof Error ? err : new Error(String(err));
    onError?.(error);
    throw error;
  }

  onDone?.();
}
