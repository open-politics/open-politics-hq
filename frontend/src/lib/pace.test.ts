import { describe, expect, test } from 'bun:test';
import { Pace, roughly } from './pace';

describe('Pace', () => {
  test('the rest at the rate of the last while, once there is enough to go by', () => {
    const pace = new Pace();
    // 100 a second, each part told as it is done.
    expect(pace.left(100, 2_000, 1_000, 1_000)).toBeNull();
    expect(pace.left(300, 2_000, 3_000, 3_000)).toBeNull();
    expect(pace.left(500, 2_000, 5_000, 5_000)).toBe(15_000);
    // Slower from here on: what it did long ago no longer counts.
    for (let s = 6; s <= 40; s++) pace.left(500 + 10 * (s - 5), 2_000, s * 1_000, s * 1_000);
    expect(pace.left(860, 2_000, 41_000, 41_000)).toBeCloseTo(114_000, 0);
  });

  test('catching up is not speed', () => {
    const pace = new Pace();
    // Twenty parts of four seconds' work each, told within a second.
    for (let k = 1; k <= 20; k++) expect(pace.left(500 * k, 20_000, 4_000 * k, 50 * k)).toBeNull();
    // Then one as it is done.
    expect(pace.left(10_500, 20_000, 84_000, 5_000)).toBe(76_000);
  });
});

test('roughly', () => {
  expect(roughly(4_000)).toBeNull();
  expect(roughly(34_000)).toBe('40 s');
  expect(roughly(89_000)).toBe('90 s');
  expect(roughly(114_000)).toBe('2 min');
  expect(roughly(600_000)).toBe('10 min');
});
