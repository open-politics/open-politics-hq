'use client';

import React, { useEffect, useMemo, useState } from 'react';
import type { AnnotationRunRead, RunModel } from '@/client';
import ModelSelect from '@/components/collection/management/ModelSelect';
import { HudButton, HudOverline, HUD_NUM, HUD_PROSE, HUD_SURFACE } from '@/components/ui/chrome';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import { useProvidersStore, type ProviderMetadata, type ProviderSelection } from '@/zustand_stores/storeProviders';

/** A model as people name it: the file, not the path, and no extension. */
export const modelName = (m: string) => m.split('/').pop()!.replace(/\.(gguf|bin|safetensors)$/i, '');

/** The endpoint and the model a run pins, under every key runs have been
 *  saved with (the backend's `plan.pinned`). Neither: the run follows the
 *  saved selection for annotation. */
export function pinnedModel(run: AnnotationRunRead): { provider: string | null; model: string | null } {
  const c = (run.configuration ?? {}) as Record<string, any>;
  return {
    provider: c.provider || c.ai_provider || null,
    model: c.model || c.ai_model || c.model_name || null,
  };
}

/** The endpoint a run pins, when it does not serve the model the run pins;
 *  null when it does, or cannot say. Only an endpoint that lists what it
 *  serves can say (llama.cpp serves one model at a time) — a curated list is
 *  not an inventory. A run left on a model its endpoint dropped reads nothing,
 *  and nothing else on the page says why. */
export function useUnserved(run: AnnotationRunRead): ProviderMetadata | null {
  const { provider, model } = pinnedModel(run);
  const endpoint = useProvidersStore((s) => s.providers.llm.find((p) => p.id === provider));
  const loadCatalog = useProvidersStore((s) => s.loadCatalog);
  const unserved = !!(model && endpoint?.listable && endpoint.models?.length
    && !endpoint.models.some((m) => m.name === model));
  // Asked again before it is believed: what an endpoint listed when the page
  // loaded says nothing about a pin made since.
  useEffect(() => {
    loadCatalog(run.infospace_id, { force: unserved }).catch(() => {});
  }, [run.infospace_id, model, unserved, loadCatalog]);
  return (unserved && endpoint) || null;
}

export const UNSERVED_TONE = 'text-amber-600 dark:text-amber-400';

/** When a model was left: the time if that was today, else the day. */
const moment = (iso: string) => {
  const at = new Date(iso);
  const now = new Date();
  if (at.toDateString() === now.toDateString()) return at.toLocaleTimeString(undefined, { timeStyle: 'short' });
  return at.toLocaleDateString(undefined, {
    day: 'numeric', month: 'short', ...(at.getFullYear() !== now.getFullYear() && { year: 'numeric' }),
  });
};

/**
 * The model a run reads with, and the way to change it. A run that lives for
 * weeks outlives the model it started on: the endpoint serves another, a
 * better one arrives. Changing it here takes effect on the run's next batch
 * and gets the run moving; what it has annotated stays as it is, and every
 * model it read with before is listed underneath with the moment it was left.
 *
 * Opened on a run whose endpoint has dropped its model, it says so, and where
 * the endpoint serves one model that one is already picked: open, switch.
 */
export function RunModelPicker({
  run,
  unserved,
  onSet,
  children,
}: {
  run: AnnotationRunRead;
  /** `useUnserved(run)`: the run's endpoint, when it does not serve the run's model. */
  unserved: ProviderMetadata | null;
  /** Move the run onto a model — or, given neither field, back onto the saved
   *  selection. Rejects when the change is refused; why is said here, next to
   *  what was asked. */
  onSet: (model: RunModel) => Promise<unknown>;
  /** The step's own reading of the model, which opens this. */
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<ProviderSelection | null>(null);
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const catalog = useProvidersStore((s) => s.providers.llm);
  const loadCatalog = useProvidersStore((s) => s.loadCatalog);
  const pin = pinnedModel(run);
  const isPinned = !!(pin.provider || pin.model);

  // Asked again on every opening. This is here because an endpoint serves
  // something else now; what it served when the page loaded is no use.
  useEffect(() => {
    if (!open) return;
    setPicked(null);
    setRefused(null);
    loadCatalog(run.infospace_id, { force: true }).catch(() => {});
  }, [open, run.infospace_id, loadCatalog]);

  // The run's own endpoint first: mostly it is the model that changes.
  const languages = useMemo(
    () => [...catalog].sort((a, b) => Number(b.id === pin.provider) - Number(a.id === pin.provider)),
    [catalog, pin.provider],
  );
  // An endpoint that serves one model leaves nothing to choose.
  const only = unserved?.models?.length === 1 ? { providerId: unserved.id, modelId: unserved.models[0].name } : null;
  const choice = picked ?? only;
  const shown = choice ?? (pin.provider ? { providerId: pin.provider, modelId: pin.model ?? undefined } : null);
  const moves = choice != null && (choice.providerId !== pin.provider || (choice.modelId ?? null) !== pin.model);
  const earlier = [...(run.trail ?? [])].reverse();

  const set = async (model: RunModel) => {
    setBusy(true);
    setRefused(null);
    try {
      await onSet(model);
      setOpen(false);
    } catch (e: any) {
      const why = e?.body?.detail;
      setRefused((typeof why === 'string' && why) || e?.message || 'The change was refused.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          title={pin.model ? `${pin.model} — change the model` : 'Change the model'}
          className="block max-w-full truncate text-left underline-offset-2 transition-colors hover:underline hover:decoration-hud-line-strong"
        >
          {children}
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        aria-label="The model this run reads with"
        className={cn(HUD_SURFACE, 'w-72 space-y-3 p-3')}
      >
        <HudOverline>Reads with</HudOverline>
        {unserved && pin.model && (
          <p className={cn(HUD_PROSE, UNSERVED_TONE, '[overflow-wrap:anywhere]')}>
            {unserved.name} does not serve {modelName(pin.model)}.
          </p>
        )}
        <ModelSelect
          providers={languages}
          value={shown}
          onChange={(selection) => { setPicked(selection); setRefused(null); }}
          placeholder={isPinned ? 'Select a model' : 'The saved default'}
        />
        <div className="flex items-center gap-3">
          <HudButton
            active={moves}
            disabled={!moves || busy}
            onClick={() => choice && void set({ provider: choice.providerId, model: choice.modelId })}
          >
            Switch
          </HudButton>
          {isPinned && (
            <button
              type="button"
              disabled={busy}
              onClick={() => void set({})}
              title="Unpin: read with the model saved for annotation, whatever that is set to"
              className="text-[11px] text-hud-dim transition-colors hover:text-hud-fg disabled:opacity-35"
            >
              Use the saved default
            </button>
          )}
        </div>
        {refused ? (
          <p role="alert" className={cn(HUD_PROSE, 'text-rose-600 dark:text-rose-400 [overflow-wrap:anywhere]')}>
            {refused}
          </p>
        ) : (
          <p className={cn(HUD_PROSE, 'text-hud-dimmer')}>
            From the next batch on. What is annotated stays as it was read; what failed is read again with Retry.
          </p>
        )}

        {earlier.length > 0 && (
          <>
            <HudOverline>Earlier</HudOverline>
            {/* The gutter keeps the scroller from clipping the last glyph of a
                tight-tracked figure. */}
            <ol className="-mr-1 max-h-24 space-y-1 overflow-y-auto pr-1">
              {earlier.map((reading) => (
                <li
                  key={reading.until}
                  className="flex items-baseline gap-2"
                  title={`${[reading.model ?? 'Saved default', reading.provider].filter(Boolean).join(' · ')}, until ${new Date(reading.until).toLocaleString()}`}
                >
                  <span className="min-w-0 flex-1 truncate text-[11px] text-hud-dim">
                    {reading.model ? modelName(reading.model) : 'Saved default'}
                    {/* Its endpoint only where that changed too. */}
                    {reading.provider && reading.provider !== pin.provider && (
                      <span className="text-hud-dimmer"> · {reading.provider}</span>
                    )}
                  </span>
                  <span className={cn(HUD_NUM, 'shrink-0 text-hud-dimmer')}>until {moment(reading.until)}</span>
                </li>
              ))}
            </ol>
          </>
        )}
      </PopoverContent>
    </Popover>
  );
}
