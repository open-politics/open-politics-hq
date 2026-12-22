/**
 * Answer Renderer
 *
 * What `ask_run` found: who did what, with whom, where and when — a line per
 * act, latest first, each opening the document that tells it. The same answer
 * stands lit on the run's network; a click on the question goes back to it.
 */

import React, { useState } from 'react';
import { FileText, Waypoints } from 'lucide-react';
import { commandRegistry } from '@/lib/commandRegistry';
import { ToolResultRenderer } from '../core/ToolResultRegistry';
import { ToolResultRenderProps } from '../shared/types';

interface Act {
  day: string | null;
  what: string;
  /** What the schema has it say of itself: planned, alleged. Answers kept
   *  from before it was told have none. */
  says?: string[];
  name: string;
  who: Record<string, string[]>;
  where: string[];
  quote: string | null;
  documents: Array<{ asset: number; title: string }>;
}

interface Answer {
  kind: 'answer';
  run_id: number;
  q: string;
  title: string;
  total: number;
  documents: number;
  capped: boolean;
  /** What of the question was not understood. */
  notes?: string[];
  acts: Act[];
}

/** Rows before "more". */
const SHOWN = 6;

const people = (who: Act['who']) => [...new Set(Object.values(who).flat())];

function AnswerCard({ result, compact, onAssetClick }: ToolResultRenderProps) {
  const a = result as Answer;
  const [all, setAll] = useState(false);
  const show = () => {
    commandRegistry.dispatch('navigate', { to: `/hq/infospaces/annotation-runner?runId=${a.run_id}` });
    commandRegistry.dispatch('runner:open', { run_id: a.run_id });
    commandRegistry.dispatch('dashboard:show', { type: 'network', run_id: a.run_id });
    commandRegistry.dispatch('graph:ask', { run_id: a.run_id, q: a.q, name: a.title });
  };
  const found = `${a.total.toLocaleString()}${a.capped ? '+' : ''} act${a.total === 1 ? '' : 's'} · ${a.documents.toLocaleString()} document${a.documents === 1 ? '' : 's'}`;

  if (compact) {
    return <span className="text-xs text-muted-foreground">{a.title} · {found}</span>;
  }
  return (
    <div className="rounded-md border bg-card text-sm">
      <button type="button" onClick={show} title={`Show on the network — ${a.q}`}
              className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-muted/50">
        <Waypoints className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1 truncate font-medium">{a.title}</span>
        <span className="shrink-0 text-xs text-muted-foreground">{found}</span>
      </button>
      {a.notes?.map((note) => (
        <p key={note} className="border-t px-3 py-1.5 text-xs text-amber-600 dark:text-amber-400">{note}</p>
      ))}
      {a.acts.length > 0 && (
        <ol className="divide-y border-t">
          {a.acts.slice(0, all ? undefined : SHOWN).map((act, k) => (
            <li key={k} className="flex gap-3 px-3 py-1.5">
              <span className="w-[4.75rem] shrink-0 pt-px text-xs tabular-nums text-muted-foreground">
                {act.day?.slice(0, 10) ?? 'no date'}
              </span>
              <div className="min-w-0 flex-1">
                <div className="text-[13px] leading-snug">
                  <span className="font-medium">{act.what}</span>
                  {!!act.says?.length && <span className="text-muted-foreground"> · {act.says.join(' · ')}</span>}
                  {' · '}{people(act.who).slice(0, 5).join(', ')}
                  {act.where.length > 0 && <span className="text-muted-foreground"> · {act.where.join(', ')}</span>}
                </div>
                {act.quote && <p className="line-clamp-2 text-xs text-muted-foreground" title={act.quote}>“{act.quote}”</p>}
                {act.documents.map((d) => (
                  <button key={d.asset} type="button" onClick={() => onAssetClick?.(d.asset)} title={d.title}
                          className="mr-2 inline-flex max-w-full items-center gap-1 text-xs text-primary/80 hover:underline">
                    <FileText className="size-3 shrink-0" /><span className="truncate">{d.title}</span>
                  </button>
                ))}
              </div>
            </li>
          ))}
        </ol>
      )}
      {a.acts.length > SHOWN && (
        <button type="button" onClick={() => setAll(!all)}
                className="w-full border-t px-3 py-1.5 text-left text-xs text-muted-foreground hover:bg-muted/50">
          {all ? 'Fewer' : `${a.acts.length - SHOWN} more${a.total > a.acts.length ? ` of the latest ${a.acts.length}` : ''}`}
        </button>
      )}
    </div>
  );
}

export const AnswerRenderer: ToolResultRenderer = {
  toolName: 'ask_run',
  canHandle: (r: any) => r?.kind === 'answer' && Array.isArray(r.acts),
  render: (props: ToolResultRenderProps) => <AnswerCard {...props} />,
  getSummary: (r: any) => `${r?.title ?? 'asked the run'} · ${r?.total ?? 0} acts`,
};
