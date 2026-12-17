'use client';

/**
 * Arriving — the graph on its way: how much of the run is in, roughly how long
 * the rest takes, or why it stopped. In the middle of the panel while there is
 * nothing to draw, at its foot while the graph grows; gone once it is whole.
 */
import { HUD_GLASS, HUD_NUM, HUD_PROSE, HudButton, HudProgress } from '@/components/ui/chrome';
import type { NetworkProgress } from '@/hooks/useNetwork';
import { roughly } from '@/lib/pace';
import { cn } from '@/lib/utils';
import { useRef } from 'react';

export function Arriving({
  progress, error, open = true, onRetry, className, style,
}: {
  /** Null before the run is open, and when nothing is on its way. */
  progress: NetworkProgress | null;
  /** Why it stopped, in the reader's words. */
  error?: string | null;
  /** Closed, it runs full and fades. */
  open?: boolean;
  onRetry: () => void;
  className?: string;
  style?: React.CSSProperties;
}) {
  // What was told last stays readable while it fades.
  const last = useRef(progress);
  if (progress) last.current = progress;
  const at = open ? progress : last.current && { ...last.current, read: last.current.total, left: null };
  const left = !error && at?.left != null ? roughly(at.left) : null;
  return (
    <div
      aria-hidden={!open}
      className={cn(
        HUD_GLASS, 'w-[280px] max-w-[92%] px-2.5 py-2 transition-opacity duration-500',
        open ? 'pointer-events-auto' : 'pointer-events-none opacity-0 delay-500', className,
      )}
      style={style}
    >
      <div className={cn(HUD_NUM, 'flex items-baseline justify-between gap-3')}>
        <span className="text-hud-fg">
          {!at ? 'Opening the run…'
            : at.read ? `${at.read.toLocaleString()} of ${at.total.toLocaleString()} results`
              : `Reading ${at.total.toLocaleString()} results`}
        </span>
        {left && <span className="text-hud-dimmer">about {left} left</span>}
      </div>
      <HudProgress className="mt-1.5" label="The graph" value={!open ? null : at?.total ? at.read / at.total : 0} />
      {error && (
        <div className="mt-2 flex items-start justify-between gap-3">
          <p className={cn(HUD_PROSE, 'min-w-0 break-words text-hud-dim')}>{error}</p>
          <HudButton size="sm" onClick={onRetry}>Try again</HudButton>
        </div>
      )}
    </div>
  );
}
