'use client';

import React, { useEffect, useState } from 'react';
import type { AnnotationRunRead, RunModel } from '@/client';
import ModelSelect from '@/components/collection/management/ModelSelect';
import { HudButton, HudOverline, HUD_NUM, HUD_PROSE, HUD_SURFACE } from '@/components/ui/chrome';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import { useProvidersStore, type ProviderSelection } from '@/zustand_stores/storeProviders';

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

const moment = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });

/**
 * The model a run reads with, and the way to change it. A run that lives for
 * weeks outlives the model it started on: the endpoint serves another, a
 * better one arrives. Changing it here takes effect on the run's next batch
 * and gets the run moving; what it has annotated stays as it is, and every
 * model it read with before is listed underneath with the moment it was left.
 */
export function RunModelPicker({
  run,
  onSet,
  children,
}: {
  run: AnnotationRunRead;
  /** Move the run onto a model — or, given neither field, back onto the saved
   *  selection. Resolves to nothing when the change was refused. */
  onSet: (model: RunModel) => Promise<unknown>;
  /** The step's own reading of the model, which opens this. */
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<ProviderSelection | null>(null);
  const [busy, setBusy] = useState(false);
  const languages = useProvidersStore((s) => s.providers.llm);
  const loadCatalog = useProvidersStore((s) => s.loadCatalog);
  const pin = pinnedModel(run);
  const isPinned = !!(pin.provider || pin.model);

  // Asked again on every opening. This is here because an endpoint serves
  // something else now; what it served when the page loaded is no use.
  useEffect(() => {
    if (!open) return;
    setPicked(null);
    loadCatalog(run.infospace_id, { force: true }).catch(() => {});
  }, [open, run.infospace_id, loadCatalog]);

  const shown = picked ?? (pin.provider ? { providerId: pin.provider, modelId: pin.model ?? undefined } : null);
  const moves = picked != null && (picked.providerId !== pin.provider || (picked.modelId ?? null) !== pin.model);
  const earlier = [...(run.trail ?? [])].reverse();

  const set = async (model: RunModel) => {
    setBusy(true);
    try {
      if (await onSet(model)) setOpen(false);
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
      <PopoverContent align="start" className={cn(HUD_SURFACE, 'w-72 space-y-3 p-3')}>
        <HudOverline>Reads with</HudOverline>
        <ModelSelect
          providers={languages}
          value={shown}
          onChange={setPicked}
          placeholder={isPinned ? 'Select a model' : 'The saved default'}
        />
        <div className="flex items-center gap-3">
          <HudButton
            active={moves}
            disabled={!moves || busy}
            onClick={() => picked && void set({ provider: picked.providerId, model: picked.modelId })}
          >
            Read with it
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
        <p className={cn(HUD_PROSE, 'text-hud-dimmer')}>
          From the next batch on. What is annotated stays as it was read; what failed is read again with Retry.
        </p>

        {earlier.length > 0 && (
          <>
            <HudOverline>Earlier</HudOverline>
            <ol className="space-y-1">
              {earlier.map((reading) => (
                <li key={reading.until} className="flex items-baseline gap-2">
                  <span className="min-w-0 flex-1 truncate text-[11px] text-hud-dim" title={reading.model ?? undefined}>
                    {reading.model ? modelName(reading.model) : 'Saved default'}
                    {reading.provider && <span className="text-hud-dimmer"> · {reading.provider}</span>}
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
