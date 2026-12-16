import { describe, expect, test } from 'bun:test';
import { frameReader } from './sse';

/** Every frame a stream yields when it arrives cut into `chunks`. */
function frames(chunks: string[]): string[] {
  const out: string[] = [];
  const feed = frameReader((frame) => out.push(frame));
  for (const chunk of chunks) feed(chunk);
  return out;
}

/** `text` cut every `size` characters. */
const cut = (text: string, size: number) =>
  Array.from({ length: Math.ceil(text.length / size) }, (_, i) => text.slice(i * size, (i + 1) * size));

const STREAM =
  'event: frame\ndata: {"watermark":7}\nid: 7\n\n' +
  ': ping\n\n' +
  'event: network\ndata: {"nodes":{"name":["Ann","Bob"]}}\nid: 7\n\n' +
  '\n\n\n' +
  'event: ready\ndata: {"cached":false}\nid: 7\n\n';

const WHOLE = [
  'event: frame\ndata: {"watermark":7}\nid: 7',
  ': ping',
  'event: network\ndata: {"nodes":{"name":["Ann","Bob"]}}\nid: 7',
  '\nevent: ready\ndata: {"cached":false}\nid: 7',
];

describe('frameReader', () => {
  test('a stream in one piece is its frames, blank ones left out', () => {
    expect(frames([STREAM])).toEqual(WHOLE);
  });

  test('the same frames however the stream is cut', () => {
    for (const size of [1, 2, 3, 7, 16, 64, STREAM.length - 1]) {
      expect(frames(cut(STREAM, size))).toEqual(WHOLE);
    }
  });

  test('the blank line that ends a frame may straddle two chunks', () => {
    expect(frames(['data: a\n', '\ndata: b\n\n'])).toEqual(['data: a', 'data: b']);
    expect(frames(['data: a', '\n', '\n', 'data: b', '\n\n'])).toEqual(['data: a', 'data: b']);
  });

  test('a frame is held until its blank line arrives', () => {
    const out: string[] = [];
    const feed = frameReader((frame) => out.push(frame));
    feed('event: network\ndata: {"big":');
    feed('"graph"}\nid: 7\n');
    expect(out).toEqual([]);
    feed('\n');
    expect(out).toEqual(['event: network\ndata: {"big":"graph"}\nid: 7']);
  });

  test('a frame in thousands of chunks costs its length, not its square', () => {
    const data = 'x'.repeat(8_000_000);
    const started = performance.now();
    const got = frames(cut(`event: network\ndata: ${data}\n\n`, 4096));
    expect(got).toHaveLength(1);
    expect(got[0].length).toBe('event: network\ndata: '.length + data.length);
    // The loop this replaced took seconds here; this takes tens of milliseconds.
    expect(performance.now() - started).toBeLessThan(1500);
  });
});
