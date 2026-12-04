'use client';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { ApiError, get, post, put, toApiError } from '@/lib/api';
import type { AnnoPayload, AnnotationView, Finding, Issue, Revision } from '@/lib/types';
import { fmtClock } from '@/lib/format';
import AnnotationEditor, { EditorApi } from '@/components/AnnotationEditor';
import { FindingRow, TaskInstruction, WorkspaceHeader, useEpisodeMedia } from '@/components/Workspace';
import { Confirm, ErrorNote, ErrorState, IssueList, Loading, StateChip } from '@/components/ui';
import type { Highlight } from '@/components/Timeline';

type SaveState = 'clean' | 'dirty' | 'saving' | 'saved' | 'error' | 'stale';
const AUTOSAVE_MS = 1500;

export default function AnnotatePage() {
  const { id } = useParams<{ id: string }>();
  const { ep, telemetry, ctrl, streams } = useEpisodeMedia(id);
  const [view, setView] = useState<AnnotationView | null>(null);
  const [draft, setDraft] = useState<Revision | null>(null);
  const [loadError, setLoadError] = useState<ApiError | null>(null);
  const [starting, setStarting] = useState(false);
  const [editorKey, setEditorKey] = useState(0);

  const [saveState, setSaveState] = useState<SaveState>('clean');
  const [savedAt, setSavedAt] = useState<Date | null>(null);
  const [saveError, setSaveError] = useState<ApiError | null>(null);
  const [issues, setIssues] = useState<Issue[] | undefined>(undefined);
  const [confirmSubmit, setConfirmSubmit] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<ApiError | null>(null);
  const [submitted, setSubmitted] = useState<{ state: string; revision_no: number } | null>(null);

  const seq = useRef(0);
  const latest = useRef<AnnoPayload | null>(null);
  const dirty = useRef(false);
  const inFlight = useRef<Promise<boolean> | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const stale = useRef(false);

  const state = ep.data?.state;
  const canAnnotate = !!ep.data?.capabilities.includes('annotate');

  const load = useCallback(async (start: boolean) => {
    setLoadError(null);
    try {
      let d: Revision | null = null;
      if (start) {
        setStarting(true);
        d = (await post<{ state: string; draft: Revision }>(`/api/episodes/${id}/annotation/start`)).draft;
        void ep.reload();
      }
      const v = await get<AnnotationView>(`/api/episodes/${id}/annotation`);
      d = d || v.draft || null;
      setView(v);
      setDraft(d);
      if (d) {
        seq.current = d.autosave_seq;
        latest.current = null;
        dirty.current = false;
        stale.current = false;
        setIssues(undefined);
        setSaveState('clean');
        setSaveError(null);
        setEditorKey((k) => k + 1);
      }
    } catch (e) {
      setLoadError(toApiError(e));
    } finally {
      setStarting(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  // Resume automatically when work is already in progress; otherwise wait for an explicit "Start".
  const booted = useRef(false);
  useEffect(() => {
    if (!ep.data || booted.current) return;
    booted.current = true;
    if (canAnnotate) void load(ep.data.state === 'annotating');
  }, [ep.data, canAnnotate, load]);

  // ---- autosave
  const save = useCallback(async (): Promise<boolean> => {
    if (stale.current) return false;
    if (inFlight.current) {
      await inFlight.current;
      if (!dirty.current) return true;
    }
    if (!dirty.current || !latest.current) return true;
    const payload = latest.current;
    dirty.current = false;
    setSaveState('saving');
    const p = (async () => {
      try {
        const r = await put<{ autosave_seq: number; saved_at: string; issues: Issue[] }>(`/api/episodes/${id}/annotation/draft`, { payload, base_seq: seq.current });
        seq.current = r.autosave_seq;
        setIssues(r.issues);
        setSavedAt(new Date(r.saved_at));
        setSaveError(null);
        setSaveState(dirty.current ? 'dirty' : 'saved'); // only "Saved" once the server has confirmed
        return true;
      } catch (e) {
        const err = toApiError(e);
        dirty.current = true;
        setSaveError(err);
        if (err.status === 409 && err.code === 'stale_draft') {
          stale.current = true; // stop autosaving: another tab/session owns a newer draft
          setSaveState('stale');
        } else setSaveState('error');
        return false;
      } finally {
        inFlight.current = null;
      }
    })();
    inFlight.current = p;
    const ok = await p;
    if (ok && dirty.current && !stale.current) {
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => void save(), AUTOSAVE_MS);
    }
    return ok;
  }, [id]);

  const onChange = useCallback((p: AnnoPayload) => {
    latest.current = p;
    dirty.current = true;
    if (stale.current) return;
    setSaveState((s) => (s === 'saving' ? s : 'dirty'));
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => void save(), AUTOSAVE_MS);
  }, [save]);
  const saveNow = useCallback(() => {
    if (timer.current) clearTimeout(timer.current);
    void save();
  }, [save]);

  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);
  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      if (dirty.current || inFlight.current) {
        e.preventDefault();
        e.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, []);

  async function submit() {
    if (submitting) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      if (timer.current) clearTimeout(timer.current);
      const ok = await save();
      if (!ok) throw new ApiError(0, 'unsaved', 'The latest changes could not be saved, so nothing was submitted. Fix the save problem and try again.');
      const r = await post<{ state: string; revision: Revision }>(`/api/episodes/${id}/annotation/submit`);
      setSubmitted({ state: r.state, revision_no: r.revision.revision_no }); // success only after the server confirmed
      setConfirmSubmit(false);
      void ep.reload();
    } catch (e) {
      const err = toApiError(e);
      setSubmitError(err);
      if (err.issues.length) setIssues(err.issues);
      setConfirmSubmit(false);
    } finally {
      setSubmitting(false);
    }
  }

  const feedbackFindings = useMemo(() => (view?.feedback?.reviews || []).flatMap((r) => r.findings), [view]);
  const highlights = useMemo<Highlight[]>(() => [
    ...feedbackFindings.filter((f) => f.start_s != null).map((f, i) => ({ key: `f${i}`, start: f.start_s!, end: f.end_s ?? f.start_s!, label: `Reviewer: ${f.rationale}`, tone: 'violet' as const })),
    ...(issues || []).filter((i) => i.start != null).map((i, k) => ({ key: `i${k}`, start: i.start!, end: i.end ?? i.start!, label: i.message, tone: i.severity === 'error' ? ('red' as const) : ('amber' as const) })),
  ], [feedbackFindings, issues]);

  if (ep.loading && !ep.data) return <Loading label="Loading episode…" />;
  if (ep.error && !ep.data) return <ErrorState error={ep.error} onRetry={ep.reload} what="the episode" />;
  if (!ep.data) return null;
  const e = ep.data;

  if (!canAnnotate) {
    return (
      <div className="ws">
        <WorkspaceHeader ep={e} mode="Annotate" />
        <div className="state-box error" role="alert">
          <strong>Permission denied</strong>
          <p>Only the annotator assigned to this episode can edit its annotation. Ask a project admin to assign it to you.</p>
          <Link className="btn" href={`/episodes/${id}`}>Back to the episode</Link>
        </div>
      </div>
    );
  }
  if (submitted) {
    return (
      <div className="ws">
        <WorkspaceHeader ep={e} mode="Annotate" />
        <div className="state-box ok" role="status">
          <strong>Submitted</strong>
          <p>Revision {submitted.revision_no} was recorded by the server. The episode is now <StateChip state={e.state === 'annotating' ? submitted.state : e.state} /> and will be routed to machine and independent human review.</p>
          <p><Link className="btn primary" href="/">Back to my work</Link> <Link className="btn" href={`/episodes/${id}`}>View episode</Link></p>
        </div>
      </div>
    );
  }
  const startable = state === 'assigned' || state === 'rework';
  if (!draft) {
    return (
      <div className="ws">
        <WorkspaceHeader ep={e} mode="Annotate" />
        {loadError && <ErrorState error={loadError} onRetry={() => load(state === 'annotating')} what="the annotation" />}
        {!loadError && startable && (
          <div className="state-box">
            <strong>{state === 'rework' ? 'This episode was returned for rework' : 'Ready to annotate'}</strong>
            <TaskInstruction text={e.task_instruction} />
            {state === 'rework' && feedbackFindings.length > 0 && (
              <ul className="finding-list left">{feedbackFindings.map((f, i) => <FindingRow key={i} f={f} />)}</ul>
            )}
            <p className="muted">Starting moves the episode to “annotating” and opens {state === 'rework' ? 'a new draft seeded from your last submission' : 'an empty draft'}. Your work autosaves.</p>
            <button className="btn primary" onClick={() => load(true)} disabled={starting} data-testid="start-annotating">{starting ? 'Starting…' : state === 'rework' ? 'Start rework' : 'Start annotating'}</button>
          </div>
        )}
        {!loadError && !startable && state !== 'annotating' && (
          <div className="state-box">
            <strong>Nothing to annotate right now</strong>
            <p>This episode is <StateChip state={state} />; annotation is only possible while it is assigned, annotating or in rework.</p>
            <Link className="btn" href={`/episodes/${id}`}>View episode</Link>
          </div>
        )}
        {!loadError && state === 'annotating' && <Loading label="Opening draft…" />}
      </div>
    );
  }
  if (!view) return <Loading />;

  const errCount = (issues || []).filter((i) => i.severity === 'error').length;
  const seekFinding = (api: EditorApi, f: Finding) => {
    if (f.target_type === 'item' && f.target_ref) api.select(f.target_ref);
    if (f.start_s != null) api.seek(f.start_s);
  };
  const statusNode = (
    <span className={`save-state s-${saveState}`} data-testid="save-state">
      {saveState === 'clean' && 'No unsaved changes'}
      {saveState === 'dirty' && 'Unsaved changes…'}
      {saveState === 'saving' && 'Saving…'}
      {saveState === 'saved' && `Saved ${savedAt ? fmtClock(savedAt) : ''}`}
      {saveState === 'error' && (
        <>Save failed — <button className="link" onClick={saveNow}>retry</button></>
      )}
      {saveState === 'stale' && 'Draft changed elsewhere'}
    </span>
  );

  return (
    <div className="ws">
      <WorkspaceHeader
        ep={e}
        mode={e.rework_count ? 'Rework' : 'Annotate'}
        status={statusNode}
        actions={
          <>
            <button className="btn" onClick={saveNow} disabled={saveState === 'saving' || saveState === 'stale' || saveState === 'clean' || saveState === 'saved'}>Save now</button>
            <button className="btn primary" onClick={() => setConfirmSubmit(true)} disabled={submitting || saveState === 'stale'} data-testid="submit">Submit for review</button>
          </>
        }
      />
      <TaskInstruction text={e.task_instruction} />
      {saveState === 'stale' && (
        <div className="note note-error banner" role="alert">
          <strong>Autosave stopped.</strong> {saveError?.message} Your unsaved edits in this tab will be discarded when you reload the server copy.
          <button className="btn small" onClick={() => load(false)}>Reload draft</button>
        </div>
      )}
      {saveState === 'error' && saveError && (
        <div className="note note-error banner" role="alert">
          Save failed: {saveError.message} <button className="btn small" onClick={saveNow}>Retry</button>
        </div>
      )}
      {submitError && (
        <div className="banner">
          <ErrorNote error={new ApiError(submitError.status, submitError.code, submitError.message)} />
        </div>
      )}
      <AnnotationEditor
        key={editorKey}
        ctrl={ctrl}
        schema={view.schema}
        streams={streams}
        telemetry={telemetry}
        initialPayload={draft.payload || { episode_labels: {}, items: [] }}
        onChange={onChange}
        issues={issues}
        onSaveNow={saveNow}
        highlights={highlights}
        highlightsTitle="Issues / feedback"
        initialTab={view.feedback?.reviews.length ? 'feedback' : 'item'}
        extraTabs={view.feedback ? [{
          key: 'feedback',
          label: 'Feedback',
          badge: feedbackFindings.length || undefined,
          tone: 'violet',
          render: (api) => (
            <div>
              <p className="muted small">Findings from the reviewer on your last submission. Click the time to jump to the evidence.</p>
              {view.feedback!.reviews.map((r) => (
                <div key={r.id} className="review-card">
                  <div className="review-verdict">Reviewer verdict <StateChip state={r.verdict} /></div>
                  {r.summary && <p className="review-summary">{r.summary}</p>}
                  <ul className="finding-list">
                    {r.findings.map((f, i) => <FindingRow key={i} f={f} items={draft.payload?.items} tracks={view.schema.tracks} onSeek={(x) => seekFinding(api, x)} />)}
                  </ul>
                </div>
              ))}
              {view.feedback!.adjudications.map((a, i) => (
                <div key={i} className="review-card">
                  <div className="review-verdict">Adjudicator decision <StateChip state={a.decision} /></div>
                  <p className="review-summary">{a.rationale}</p>
                </div>
              ))}
              {!view.feedback!.reviews.length && !view.feedback!.adjudications.length && <p className="muted">No written feedback was recorded.</p>}
            </div>
          ),
        }] : undefined}
      />
      {confirmSubmit && (
        <Confirm title="Submit this annotation for review?" confirmLabel="Submit for review" busy={submitting} onConfirm={submit} onClose={() => setConfirmSubmit(false)}>
          <p>The draft is saved first, then frozen as an immutable revision and sent to machine review and an independent human reviewer. You cannot edit it afterwards unless it is returned for rework.</p>
          {errCount > 0 && (
            <div className="note note-error">
              The last saved draft has {errCount} validation error(s); the server will refuse the submission until they are fixed.
              <IssueList issues={(issues || []).filter((i) => i.severity === 'error')} />
            </div>
          )}
        </Confirm>
      )}
    </div>
  );
}
