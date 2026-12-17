/** How much of the work the pace is read from. */
const LATELY = 15_000;
/** Less than this says nothing about the rest. */
const ENOUGH = 3_000;

/**
 * Pace — how long the rest of a long reading takes, by how fast it went lately.
 *
 * By the clock of whoever does the work, not by when word of it arrives: to
 * someone who joins late, all that was done before comes at once, and would
 * pass for speed.
 */
export class Pace {
  private told: Array<{ read: number; ms: number }> = [];
  private at = 0;

  /** Milliseconds left, with `read` of `total` done after `ms` of work; null
   *  while there is nothing to go by. */
  left(read: number, total: number, ms: number, now = performance.now()): number | null {
    const last = this.told[this.told.length - 1];
    // Told much faster than it was done: the past, being caught up with.
    const past = !last || now - this.at < (ms - last.ms) / 2;
    this.at = now;
    this.told.push({ read, ms });
    while (this.told.length > 2 && this.told[1].ms <= ms - LATELY) this.told.shift();
    const first = this.told[0];
    if (past || ms - first.ms < ENOUGH || read <= first.read) return null;
    return Math.max(0, total - read) * (ms - first.ms) / (read - first.read);
  }
}

/** A time left, as roughly as it is known; null when it is all but over. */
export function roughly(ms: number): string | null {
  const s = ms / 1000;
  if (s < 10) return null;
  return s < 90 ? `${Math.ceil(s / 10) * 10} s` : `${Math.round(s / 60)} min`;
}
