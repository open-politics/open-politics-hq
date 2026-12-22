import { describe, expect, test } from 'bun:test';
import { commandRegistry } from './commandRegistry';

describe('a command for a surface', () => {
  test('waits for one to mount, then runs once', () => {
    const got: unknown[] = [];
    commandRegistry.dispatch('pane:show', 1);
    const gone = commandRegistry.registerSurface('pane', { show: (p) => { got.push(p); } });
    expect(got).toEqual([1]);
    commandRegistry.dispatch('pane:show', 2);
    expect(got).toEqual([1, 2]);
    gone();
  });

  test('several wait, and run in the order they came', () => {
    const got: unknown[] = [];
    for (const q of ['first', 'second', 'third']) commandRegistry.dispatch('pane:ask', q);
    const gone = commandRegistry.registerSurface('pane', { ask: (q) => { got.push(q); } });
    expect(got).toEqual(['first', 'second', 'third']);
    gone();
    commandRegistry.registerSurface('pane', { ask: (q) => { got.push(q); } })();
    expect(got).toHaveLength(3);
  });

  test('is kept when what is open is not what it is for', () => {
    const got: string[] = [];
    const surface = (run: number) => commandRegistry.registerSurface('pane', {
      show: (p) => { if (p.run !== run) return false; got.push(`${run}:${p.q}`); },
    });
    const first = surface(1);
    commandRegistry.dispatch('pane:show', { run: 2, q: 'who' });
    expect(got).toEqual([]);
    first();
    const second = surface(2);
    expect(got).toEqual(['2:who']);
    second();
    surface(2)();
    expect(got).toEqual(['2:who']);
  });
});
