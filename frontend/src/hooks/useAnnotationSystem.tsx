'use client';

import { useState, useCallback, useEffect, useRef } from 'react';
import { useInfospaceStore } from '@/zustand_stores/storeInfospace';
import { toast } from 'sonner';
import { 
    AnnotationRunParams,
    AnnotationSchemaFormData
} from '@/lib/annotations/types';
import { adaptSchemaFormDataToSchemaCreate } from '@/lib/annotations/adapters';
import {
    AnnotationRunRead,
    AnnotationRunUpdate,
    AnnotationSchemaRead,
    AnnotationSchemaCreate,
    AnnotationSchemaUpdate,
    AssetRead,
    AnnotationRead,
    AnnotationRunCreate,
    Message,
    RunContinued,
    RunModel
} from '@/client';
import {
    AnnotationSchemasService,
    RunsService,
    AnnotationsService,
    AssetsService,
} from '@/client';

/** The run as it was, when nothing anyone looks at has changed — so a poll
 *  that finds the run where it was re-renders nothing downstream. */
function keepIfSame(prev: AnnotationRunRead, next: AnnotationRunRead): AnnotationRunRead {
  const same =
    prev.updated_at === next.updated_at &&
    prev.status === next.status &&
    prev.progress_current === next.progress_current &&
    prev.progress_total === next.progress_total &&
    prev.live === next.live;
  if (same) return prev;
  // A read that left before a stream event can land after it. Within one
  // status, progress only goes forward; and a run the stream has seen finish
  // is not sent back to running by an older read of it.
  const older = !!prev.updated_at && !!next.updated_at && Date.parse(next.updated_at) < Date.parse(prev.updated_at);
  if (older) return prev;
  if (next.status === prev.status && (next.progress_current ?? 0) < (prev.progress_current ?? 0)) {
    return { ...next, progress_current: prev.progress_current };
  }
  return next;
}

export function useAnnotationSystem({ autoLoadRuns = false } = {}) {
  const { activeInfospace } = useInfospaceStore();
  const [runs, setRuns] = useState<AnnotationRunRead[]>([]);
  const [activeRun, setActiveRun] = useState<AnnotationRunRead | null>(null);
  const activeRunIdRef = useRef<number | null>(null);
  activeRunIdRef.current = activeRun?.id ?? null;
  const [isLoadingRuns, setIsLoadingRuns] = useState(false);
  const [isCreatingRun, setIsCreatingRun] = useState(false);
  const [isRetryingRun, setIsRetryingRun] = useState(false);
  const [isAnnotating, setIsAnnotating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [schemas, setSchemas] = useState<AnnotationSchemaRead[]>([]);
  const [isLoadingSchemas, setIsLoadingSchemas] = useState(false);
  const [isRetryingResultId, setIsRetryingResultId] = useState<number|null>(null);

  const loadSchemas = useCallback(async (options: { force?: boolean; includeArchived?: boolean } = {}) => {
    if (!activeInfospace?.id) return;
    
    const { force = false, includeArchived = false } = options;

    setIsLoadingSchemas(true);
    try {
      const response = await AnnotationSchemasService.listAnnotationSchemas({
        infospaceId: activeInfospace.id, 
        limit: 1000,
        includeArchived: includeArchived,
      });
      setSchemas(response.data);
    } catch(e: any) {
      toast.error("Failed to load schemas.", { description: e.body?.detail || e.message });
      setError(e.body?.detail || e.message);
    } finally {
      setIsLoadingSchemas(false);
    }
  }, [activeInfospace]);

  const createSchema = useCallback(async (formData: AnnotationSchemaFormData): Promise<AnnotationSchemaRead | null> => {
    if (!activeInfospace?.id) return null;
    try {
      const requestBody: AnnotationSchemaCreate = adaptSchemaFormDataToSchemaCreate(formData);
      const newSchema = await AnnotationSchemasService.createAnnotationSchema({infospaceId: activeInfospace.id, requestBody });
      setSchemas(prev => [newSchema, ...prev]);
      toast.success("Schema created successfully.");
      return newSchema;
    } catch (e: any) {
        toast.error("Failed to create schema.", { description: e.body?.detail || e.message });
        return null;
    }
  }, [activeInfospace]);

  const archiveSchema = useCallback(async (schemaId: number) => {
    if (!activeInfospace?.id) return;
    try {
      await AnnotationSchemasService.deleteAnnotationSchema({infospaceId: activeInfospace.id, schemaId});
      setSchemas(p => p.map(s => s.id === schemaId ? { ...s, is_active: false } : s)); 
      toast.success("Schema archived successfully.");
    } catch (e: any) {
       toast.error(`Failed to archive schema ${schemaId}.`, { description: e.body?.detail || e.message });
       throw e; // re-throw for component to handle
    }
  }, [activeInfospace]);

  const restoreSchema = useCallback(async (schemaId: number) => {
    if (!activeInfospace?.id) return;
    try {
      const restoredSchema = await AnnotationSchemasService.restoreAnnotationSchema({infospaceId: activeInfospace.id, schemaId: schemaId});
      setSchemas(p => p.map(s => s.id === schemaId ? restoredSchema : s));
      toast.success("Schema restored successfully.");
    } catch (e: any) {
       toast.error(`Failed to restore schema ${schemaId}.`, { description: e.body?.detail || e.message });
       throw e;
    }
  }, [activeInfospace]);

  const updateScheme = useCallback(async (schemeId: number, data: AnnotationSchemaUpdate): Promise<AnnotationSchemaRead | null> => {
    if (!activeInfospace?.id) {
        toast.error("An active infospace is required to update a schema.");
        return null;
    }
    try {
        const updatedSchema = await AnnotationSchemasService.updateAnnotationSchema({
            infospaceId: activeInfospace.id,
            schemaId: schemeId,
            requestBody: data,
        });
        setSchemas(prev => prev.map(s => s.id === schemeId ? updatedSchema : s));
        toast.success("Schema updated successfully.");
        return updatedSchema;
    } catch (e: any) {
        toast.error("Failed to update schema.", { description: e.body?.detail || e.message });
        return null;
    }
  }, [activeInfospace]);

  const extendRun = useCallback(async (params: {
    runId: number;
    assetIds?: number[];
    bundleId?: number | null;
    schemaIds?: number[];
    configurationOverrides?: Record<string, any>;
  }): Promise<AnnotationRunRead | null> => {
    if (!activeInfospace?.id) {
      toast.error("An active infospace is required to extend a run.");
      return null;
    }
    try {
      // Extension now grows the SAME run in place and re-pends it — the
      // response is that run, flipped back to PENDING. No child row.
      const updatedRun = await RunsService.extendRun({
        infospaceId: activeInfospace.id,
        runId: params.runId,
        requestBody: {
          asset_ids: params.assetIds && params.assetIds.length > 0 ? params.assetIds : null,
          bundle_id: params.bundleId ?? null,
          schema_ids: params.schemaIds && params.schemaIds.length > 0 ? params.schemaIds : null,
          configuration_overrides: params.configurationOverrides ?? null,
        },
      });
      toast.success(`Run "${updatedRun.name}" extended — processing the new items.`);
      // It's the same run: swap it into the active slot and the list so the
      // status (now PENDING) and progress reflect the new pass immediately.
      setActiveRun(prev => (prev && prev.id === updatedRun.id ? updatedRun : prev));
      setRuns(prev => prev.map(r => (r.id === updatedRun.id ? updatedRun : r)));
      return updatedRun;
    } catch (e: any) {
      toast.error("Failed to extend run.", { description: e.body?.detail || e.message });
      return null;
    }
  }, [activeInfospace]);

  const createRun = useCallback(async (params: AnnotationRunParams): Promise<AnnotationRunRead | null> => {
    if (!activeInfospace?.id) {
        toast.error("An active infospace is required to create a run.");
        return null;
    }
    setIsCreatingRun(true);
    try {
        // One or more watched bundles. The single FK (source_bundle_id) gets the
        // first for back-compat (monitoring filter); the full list rides in
        // configuration.source_bundle_ids, which the scope resolver unions.
        const watchedBundles = params.sourceBundleIds && params.sourceBundleIds.length > 0
            ? params.sourceBundleIds
            : (params.sourceBundleId != null ? [params.sourceBundleId] : []);

        const runCreatePayload: AnnotationRunCreate = {
            name: params.name,
            description: params.description,
            schema_ids: params.schemaIds,
            target_asset_ids: params.assetIds && params.assetIds.length > 0 ? params.assetIds : undefined,
            target_bundle_id: params.bundleId,
            source_bundle_id: watchedBundles.length > 0 ? watchedBundles[0] : null,
            live: params.live, // Keep the run live: reconcile new content over time
            canon_ids: params.canonIds && params.canonIds.length > 0 ? params.canonIds : undefined,
            configuration: {
                ...(params.configuration || {}),
                ...(watchedBundles.length > 0 ? { source_bundle_ids: watchedBundles } : {}),
            },
        };

        const newRun = await RunsService.createRun({
            infospaceId: activeInfospace.id,
            requestBody: runCreatePayload
        });
        toast.success(`Run "${newRun.name}" created successfully and is now processing.`);
        setRuns(prev => [newRun, ...prev]);
        setActiveRun(newRun);
        return newRun;
    } catch (e: any) {
        toast.error("Failed to create run.", { description: e.body?.detail || e.message });
        return null;
    } finally {
        setIsCreatingRun(false);
    }
  }, [activeInfospace]);
  
  const loadRuns = useCallback(async () => {
    if (!activeInfospace?.id) return;
    setIsLoadingRuns(true);
    try {
      const response = await RunsService.listRuns({infospaceId: activeInfospace.id, limit: 1000 });
      setRuns(response.data);
      
      // Update activeRun if it exists in the updated runs
      setActiveRun(prevActiveRun => {
        if (prevActiveRun) {
          const updatedActiveRun = response.data.find(run => run.id === prevActiveRun.id);
          if (updatedActiveRun) {
            return keepIfSame(prevActiveRun, updatedActiveRun);
          }
        }
        return prevActiveRun;
      });
    } catch (e: any) {
      toast.error("Failed to load runs.", { description: e.body?.detail || e.message });
      setError(e.body?.detail || e.message);
    } finally {
      setIsLoadingRuns(false);
    }
  }, [activeInfospace]);

  // The open run, re-read on its own — what a page watching one run polls,
  // rather than the whole run list. Quiet: no loading state, no toast.
  const refreshActiveRun = useCallback(async () => {
    const id = activeRunIdRef.current;
    if (!activeInfospace?.id || id == null) return;
    try {
      const fresh = await RunsService.getRun({ infospaceId: activeInfospace.id, runId: id, includeCounts: false });
      setActiveRun((prev) => (prev && prev.id === fresh.id ? keepIfSame(prev, fresh) : prev));
    } catch {
      // The next poll, or the stream, will catch up.
    }
  }, [activeInfospace]);

  const deleteRun = useCallback(async (runId: number) => {
    if (!activeInfospace?.id) return;
    try {
      await RunsService.deleteRun({infospaceId: activeInfospace.id, runId: runId});
      setRuns(p => p.filter(r => r.id !== runId));
      if (activeRun?.id === runId) {
        setActiveRun(null);
      }
      toast.success(`Run ${runId} deleted.`);
    } catch (e: any) {
       toast.error(`Failed to delete run ${runId}.`, { description: e.body?.detail || e.message });
       throw e; // re-throw for component to handle
    }
  }, [activeInfospace, activeRun?.id]);

  const loadRun = useCallback(async (runId: number) => {
    if (!activeInfospace?.id) return;
    const run = runs.find(r => r.id === runId);
    if (run) {
      setActiveRun(run);
    } else {
      try {
        const fetchedRun = await RunsService.getRun({infospaceId: activeInfospace.id, runId: runId});
        setActiveRun(fetchedRun);
      } catch (e: any) {
        toast.error(`Failed to load run ${runId}.`, { description: e.body?.detail || e.message });
      }
    }
  }, [runs, activeInfospace]);
  
  const retryJobFailures = useCallback(async (runId: number): Promise<Message | null> => { 
    if (!activeInfospace?.id) return null;
    setIsRetryingRun(true);
    try {
      const response = await RunsService.retryFailedAnnotations({infospaceId: activeInfospace.id, runId: runId});
      toast.info(`Retrying failures for run ${runId}`);
      // After triggering, we should probably poll or refresh the run details
      loadRun(runId);
      return response;
    } catch (e: any) {
      toast.error(`Failed to retry run ${runId}.`, { description: e.body?.detail || e.message });
      return null;
    } finally {
      setIsRetryingRun(false);
    }
  }, [activeInfospace, loadRun]);
  
  // Get a run moving now rather than at the reconciler's next pass, and say
  // what that did. The page's poll and stream carry the new status in.
  const continueRun = useCallback(async (runId: number): Promise<RunContinued | null> => {
    if (!activeInfospace?.id) return null;
    try {
      const result = await RunsService.continueRun({ infospaceId: activeInfospace.id, runId });
      toast.info(
        result.verdict === 'reclaimed' ? 'Its worker had stopped. Back in the queue.'
        : result.verdict === 'dispatched' ? 'Asked a worker to pick it up.'
        : result.verdict === 'repended' ? 'New material in scope. Reading it.'
        : result.verdict === 'restarted' ? 'Back in the queue. Trying again.'
        : result.run.status === 'running' ? 'A worker is already on it.'
        : 'Nothing left to read.',
      );
      return result;
    } catch (e: any) {
      toast.error('Could not continue the run.', { description: e.body?.detail || e.message });
      return null;
    }
  }, [activeInfospace]);

  // Move a run onto another model — or, given neither field, back onto the
  // saved selection — and get it moving. The backend keeps what it replaces
  // on the run's trail; null means the change was refused, and why was said.
  const setRunModel = useCallback(async (runId: number, model: RunModel): Promise<RunContinued | null> => {
    if (!activeInfospace?.id) return null;
    try {
      const result = await RunsService.setRunModel({ infospaceId: activeInfospace.id, runId, requestBody: model });
      toast.success(model.model ? `Reads with ${model.model} from the next batch on.` : 'Reads with the saved default from the next batch on.', {
        description:
          result.verdict === 'restarted' ? 'The run is back in the queue.'
          : result.verdict === 'repended' ? 'New material in scope. Reading it.'
          : result.verdict ? 'Asked a worker to pick it up.'
          : undefined,
      });
      return result;
    } catch (e: any) {
      toast.error('Could not change the model.', { description: e.body?.detail || e.message });
      return null;
    }
  }, [activeInfospace]);

  const retrySingleResult = useCallback(async (resultId: number, customPrompt?: string): Promise<AnnotationRead | null> => {
      if (!activeInfospace?.id) return null;
      setIsRetryingResultId(resultId);
      try {
        // Use the generated service method with proper request body
        const result = await AnnotationsService.retrySingleAnnotation({
          infospaceId: activeInfospace.id, 
          annotationId: resultId,
          requestBody: {
            custom_prompt: customPrompt || null
          }
        });
        
        toast.success(customPrompt ? "Annotation re-processed with custom guidance." : "Annotation re-processed successfully.");
        return result;
      } catch(e: any) {
        toast.error("Failed to retry annotation.", { description: e.body?.detail || e.message });
        return null;
      } finally {
        setIsRetryingResultId(null);
      }
  }, [activeInfospace]);

  const updateJob = useCallback(async (jobId: number, data: AnnotationRunUpdate): Promise<AnnotationRunRead | null> => {
    if(!activeInfospace?.id) return null;
    // Optimistic: apply locally first so toggles (e.g. live on/off) feel instant
    // instead of stalling on the round-trip. Snapshot for rollback on failure.
    const prevRuns = runs;
    const prevActive = activeRun;
    setRuns(prev => prev.map(r => r.id === jobId ? ({ ...r, ...data } as AnnotationRunRead) : r));
    if (activeRun?.id === jobId) {
      setActiveRun(prev => (prev ? ({ ...prev, ...data } as AnnotationRunRead) : prev));
    }
    try {
      const updatedRun = await RunsService.updateRun({ infospaceId: activeInfospace.id, runId: jobId, requestBody: data });
      setRuns(prev => prev.map(r => r.id === jobId ? updatedRun : r));
      if (activeRun?.id === jobId) {
        setActiveRun(updatedRun);
      }
      return updatedRun;
    } catch (e: any) {
      // Roll back the optimistic change.
      setRuns(prevRuns);
      if (prevActive?.id === jobId) setActiveRun(prevActive);
      toast.error("Failed to update run.", { description: e.body?.detail || e.message });
      return null;
    }
  }, [activeInfospace, activeRun, runs]);

  useEffect(() => {
    if (autoLoadRuns && activeInfospace?.id) {
        loadRuns();
    }
  }, [autoLoadRuns, activeInfospace, loadRuns]);

  return {
    createRun,
    extendRun,
    runs,
    loadRuns,
    refreshActiveRun,
    deleteRun,
    activeRun,
    setActiveRun,
    loadRun,
    isLoadingRuns,
    isCreatingRun,
    isAnnotating,
    retryJobFailures,
    continueRun,
    setRunModel,
    isRetryingRun,
    error,
    schemas,
    isLoadingSchemas,
    loadSchemas,
    createSchema,
    archiveSchema,
    restoreSchema,
    updateScheme,
    isRetryingResultId,
    retrySingleResult,
    // Aliases for compatibility with old components
    activeJob: activeRun,
    isClassifying: isAnnotating,
    isRetryingJob: isRetryingRun,
    loadJob: loadRun,
    updateJob
  };
}