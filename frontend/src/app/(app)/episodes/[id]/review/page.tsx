'use client';
import { useCallback, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { ApiError, get, post, toApiError } from '@/lib/api';
import { useApi } from '@/lib/useApi';
import type { AnnoPayload, EpisodeDetail, Finding, FindingKind, ReviewWorkspace, Severity } from '@/lib/types';
import { usePlayerTime } from '@/lib/player';
import { describeItem, emptyPayload, itemEnd, itemStart, normalizePayload, round3, RANGE_TYPES } from '@/lib/anno';
import { fmtTime } from '@/lib/format';
import AnnotationEditor from '@/components/AnnotationEditor';
import { Transport, VideoGrid } from '@/components/Player';
import Timeline, { Highlight, TimelineSel } from '@/components/Timeline';
import { EpisodeFieldsView } from '@/components/EpisodeFields';
import { DiffList } from '@/components/Diffs';
import { FindingRow, ReadOnlyBoxes, ReviewCard, TaskInstruction, WorkspaceHeader, useEpisodeMedia, useTransportKeys } from '@/components/Workspace';
import { Confirm, ErrorNote, ErrorState, Loading, StateChip, Tabs } from '@/components/ui';

const CATEGORIES = ['boundary', 'label', 'missing', 'extra', 'outcome', 'caption', 'bbox', 'synchronization', 'general'];
const blankFinding = (): Finding => ({ kind: 'reject', severity: 'major', category: 'general', target_type: 'episode', target_ref: null, start_s: null, end_s: null, stream: null, rationale: '', confidence: null, correction: null });

export default function ReviewPage() {
  const { id } = useParams<{ id: string }>();
  const media = useEpisodeMedia(id);
  const ws = useApi<ReviewWorkspace>(`/api/episodes/${id}/review`);

  if ((media.ep.loading && !media.ep.data) || (ws.loading && !ws.data)) return <Loading label="Loading review…" />;
  if (media.ep.error && !media.ep.data) return <ErrorState error={media.ep.error} onRetry={media.ep.reload} what="the episode" />;
  if (ws.error && !ws.data) return <ErrorState error={ws.error} onRetry={ws.reload} what="the review workspace" needRole="assigned reviewer" />;
  if (!media.ep.data || !ws.data) return null;
  const ep = media.ep.data;
  const w = ws.data;

  if (w.phase === 'blind') return <BlindPass id={id} ep={ep} w={w} media={media} onDone={() => { void ws.reload(); void media.ep.reload(); }} />;
  if (w.phase === 'final') return <FinalReview id={id} ep={ep} w={w} media={media} onRouted={() => void media.ep.reload()} />;
  return (
    <div className="ws">
      <WorkspaceHeader ep={ep} mode="Review" />
      <div className="state-box">
        <strong>{w.phase === 'waiting_for_submission' ? 'Waiting for the annotator' : 'No open review'}</strong>
        <p>
          {w.phase === 'waiting_for_submission'
            ? 'You are the assigned reviewer, but the annotation has not been submitted yet. The episode will appear in your queue when it is ready.'
            : <>This episode is <StateChip state={w.episode_state} />; there is nothing for you to review on it right now.</>}
        </p>
        <Link className="btn" href="/">Back to my work</Link>
      </div>
    </div>
  );
}

type Media = ReturnType<typeof useEpisodeMedia>;

// ------------------------------------------------------------------ phase 1: independent (blind) pass
function BlindPass({ id, ep, w, media, onDone }: { id: string; ep: EpisodeDetail; w: ReviewWorkspace; media: Media; onDone: () => void }) {
  const storeKey = `das.blind.${id}`;
  const initial = useMemo<AnnoPayload>(() => {
    try {
      const raw = localStorage.getItem(storeKey);
      if (raw) return normalizePayload(JSON.parse(raw));
    } catch {
      /* ignore a corrupt local copy */
    }
    return emptyPayload();
  }, [storeKey]);
  const payload = useRef<AnnoPayload>(initial);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [touched, setTouched] = useState(false);
  const fields = w.schema.episode_fields || [];
  const compareTracks = (w.schema.tracks || []).filter((t) => w.compare_tracks.includes(t.key) && t.type === 'segment');

  const onChange = useCallback((p: AnnoPayload) => {
    payload.current = p;
    setTouched(true);
    try {
      localStorage.setItem(storeKey, JSON.stringify(p));
    } catch {
      /* storage full / disabled: the pass simply is not kept across reloads */
    }
  }, [storeKey]);

  async function submit() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await post(`/api/episodes/${id}/review/blind`, { payload: payload.current });
      localStorage.removeItem(storeKey);
      setConfirm(false);
      onDone(); // the server now reports phase "final"
    } catch (e) {
      setError(toApiError(e));
      setConfirm(false);
    } finally {
      setBusy(false);
    }
  }
  const missing = fields.filter((f) => f.required && (f.type === 'enum' || f.type === 'bool' || f.type === 'number') && (payload.current.episode_labels[f.key] == null || payload.current.episode_labels[f.key] === ''));
  void touched;

  return (
    <div className="ws">
      <WorkspaceHeader
        ep={ep}
        mode="Review · independent pass"
        status={<span className="save-state">Kept in this browser until you submit</span>}
        actions={<button className="btn primary" onClick={() => setConfirm(true)} disabled={busy}>Submit independent pass</button>}
      />
      <TaskInstruction text={w.task_instruction} />
      <div className="note note-info banner">
        <strong>Blind review.</strong> The annotator’s work and the machine reviews are hidden until you submit your own independent pass. Watch the episode, answer the episode fields
        {compareTracks.length > 0 && <> and, if you can, segment <em>{compareTracks.map((t) => t.label || t.key).join(', ')}</em> yourself</>}. Your answers are then compared with the annotation.
      </div>
      {error && <div className="banner"><ErrorNote error={error} /></div>}
      <AnnotationEditor
        ctrl={media.ctrl}
        schema={w.schema}
        streams={media.streams}
        telemetry={media.telemetry}
        initialPayload={initial}
        onChange={onChange}
        restrictTracks={compareTracks.map((t) => t.key)}
        initialTab="episode"
        issues={error?.issues.length ? error.issues : undefined}
        groupTitle="Your independent pass"
      />
      {confirm && (
        <Confirm title="Submit your independent pass?" confirmLabel="Submit and reveal the annotation" busy={busy} onConfirm={submit} onClose={() => setConfirm(false)}>
          <p>This is recorded as your blind pass and cannot be changed afterwards. The annotator’s work is revealed next, together with a comparison.</p>
          {missing.length > 0 && <p className="note note-error">Required fields still empty: {missing.map((f) => f.label || f.key).join(', ')}. The server will refuse the submission.</p>}
        </Confirm>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ phase 2: compare + findings + verdict
function FinalReview({ id, ep, w, media, onRouted }: { id: string; ep: EpisodeDetail; w: ReviewWorkspace; media: Media; onRouted: () => void }) {
  const { ctrl, streams, telemetry } = media;
  useTransportKeys(ctrl);
  const time = usePlayerTime(ctrl, 15);
  const tracks = w.schema.tracks || [];
  const fields = w.schema.episode_fields || [];
  const anno = w.annotation!.payload || emptyPayload();
  const blind = w.blind;
  const cmp = w.comparison;
  const [tab, setTab] = useState(cmp && (cmp.label_diffs.length || cmp.segment_diffs.length) ? 'compare' : 'annotation');
  const [sel, setSel] = useState<TimelineSel | null>(null);
  const [findings, setFindings] = useState<Finding[]>([]);
  const [form, setForm] = useState<Finding>(blankFinding);
  const [formError, setFormError] = useState<string | null>(null);
  const [corr, setCorr] = useState<{ value: string; del: boolean; label: string; start: string; end: string }>({ value: '', del: false, label: '', start: '', end: '' });
  const [verdict, setVerdict] = useState<'approve' | 'reject' | 'uncertain' | ''>('');
  const [summary, setSummary] = useState('');
  const [confidence, setConfidence] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [routed, setRouted] = useState<{ state: string | null; message: string } | null>(null);

  const selItem = sel?.group === 'annotator' ? anno.items.find((i) => i.id === sel.id) || null : null;

  const targetItem = (itemId: string) => {
    const it = anno.items.find((i) => i.id === itemId);
    if (!it) return;
    setForm((f) => ({ ...f, target_type: 'item', target_ref: it.id, start_s: round3(itemStart(it)), end_s: round3(itemEnd(it)), stream: it.stream || f.stream }));
    setCorr({ value: '', del: false, label: it.label || '', start: String(it.start ?? ''), end: String(it.end ?? '') });
    setTab('findings');
  };
  const targetField = (key: string) => {
    setForm((f) => ({ ...f, target_type: 'field', target_ref: key, category: f.category === 'general' ? 'label' : f.category }));
    setCorr((c) => ({ ...c, value: '' }));
    setTab('findings');
  };

  function addFinding() {
    setFormError(null);
    if (!form.rationale.trim()) return setFormError('A rationale is required for every finding.');
    if (form.target_type !== 'episode' && !form.target_ref) return setFormError('Choose the item or field this finding is about.');
    if (form.start_s != null && form.end_s != null && form.end_s < form.start_s) return setFormError('Evidence end must not be before its start.');
    let correction: Record<string, unknown> | null = null;
    if (form.kind === 'correction') {
      if (form.target_type === 'field') {
        const fd = fields.find((f) => f.key === form.target_ref);
        if (corr.value === '') return setFormError('Enter the corrected value.');
        correction = { value: fd?.type === 'bool' ? corr.value === 'true' : fd?.type === 'number' ? Number(corr.value) : corr.value };
      } else if (form.target_type === 'item') {
        const it = anno.items.find((i) => i.id === form.target_ref);
        if (corr.del) correction = { delete: true };
        else if (it) {
          const fixed = { ...it, label: corr.label || it.label };
          if (RANGE_TYPES.has(it.type)) {
            const s = Number(corr.start);
            const e = Number(corr.end);
            if (!isFinite(s) || !isFinite(e) || e <= s) return setFormError('Corrected start/end must be numbers with start < end.');
            fixed.start = round3(s);
            fixed.end = round3(e);
          }
          correction = { item: fixed };
        }
      } else return setFormError('A correction must target a field or an item.');
    }
    setFindings((l) => [...l, { ...form, rationale: form.rationale.trim(), correction }]);
    setForm((f) => ({ ...blankFinding(), kind: f.kind, severity: f.severity, stream: f.stream }));
  }

  const needsReason = verdict === 'reject' && !findings.some((f) => f.kind === 'reject' || f.kind === 'correction');

  async function submit() {
    if (busy || !verdict) return;
    setBusy(true);
    setError(null);
    try {
      const r = await post<{ submission_id: string; message: string }>(`/api/episodes/${id}/review/final`, {
        verdict, summary: summary.trim(), confidence: confidence === '' ? null : Number(confidence), findings,
      });
      setConfirm(false);
      setRouted({ state: null, message: r.message });
      // routing is asynchronous (202): poll until the episode leaves independent_review
      let state: string | null = null;
      for (let i = 0; i < 40 && !state; i++) {
        await new Promise((res) => setTimeout(res, 750));
        try {
          const e = await get<EpisodeDetail>(`/api/episodes/${id}`);
          if (e.state !== 'independent_review') state = e.state;
        } catch (e) {
          if (toApiError(e).status === 404 || toApiError(e).status === 403) break;
        }
      }
      setRouted({ state, message: r.message });
      onRouted();
    } catch (e) {
      setError(toApiError(e));
      setConfirm(false);
    } finally {
      setBusy(false);
    }
  }

  const highlights = useMemo<Highlight[]>(() => [
    ...(cmp?.segment_diffs || []).map((d, i) => ({ key: `d${i}`, start: d.start, end: d.end, label: `Difference (${d.kind}) on ${d.track}`, tone: 'amber' as const })),
    ...w.machine_reviews.flatMap((r, ri) => r.findings.filter((f) => f.start_s != null).map((f, i) => ({ key: `m${ri}-${i}`, start: f.start_s!, end: f.end_s ?? f.start_s!, label: `${r.reviewer_type}: ${f.rationale}`, tone: 'violet' as const }))),
    ...findings.filter((f) => f.start_s != null).map((f, i) => ({ key: `o${i}`, start: f.start_s!, end: f.end_s ?? f.start_s!, label: `Your finding: ${f.rationale}`, tone: 'red' as const })),
  ], [cmp, w.machine_reviews, findings]);

  if (routed) {
    return (
      <div className="ws">
        <WorkspaceHeader ep={ep} mode="Review" />
        <div className="state-box ok" role="status">
          <strong>Review recorded</strong>
          {routed.state ? (
            <p>
              The episode was routed to <StateChip state={routed.state} />.{' '}
              {routed.state === 'rework' && 'The annotator will see your findings.'}
              {routed.state === 'adjudication' && 'A disagreement, flag or uncertainty needs an adjudicator.'}
              {routed.state === 'episode_approved' && 'It is approved and waits for the batch quality gate.'}
            </p>
          ) : busy ? (
            <p><span className="spinner" aria-hidden /> {routed.message}…</p>
          ) : (
            <p>{routed.message}. Routing is taking longer than usual; check the episode in a moment.</p>
          )}
          <p><Link className="btn primary" href="/">Back to my work</Link></p>
        </div>
      </div>
    );
  }

  const seekFinding = (f: Finding) => {
    if (f.target_type === 'item' && f.target_ref) setSel({ group: 'annotator', id: f.target_ref });
    if (f.start_s != null) ctrl.seek(f.start_s);
  };
  const machineFindings = w.machine_reviews.reduce((n, r) => n + r.findings.length, 0);
  const tgtField = form.target_type === 'field' ? fields.find((f) => f.key === form.target_ref) : undefined;
  const tgtItem = form.target_type === 'item' ? anno.items.find((i) => i.id === form.target_ref) : undefined;

  return (
    <div className="ws">
      <WorkspaceHeader
        ep={ep}
        mode="Review · compare & decide"
        status={<span className="save-state">{findings.length} finding(s) · verdict {verdict || 'not set'}</span>}
        actions={<button className="btn primary" disabled={!verdict || busy} onClick={() => setConfirm(true)}>Submit review</button>}
      />
      <TaskInstruction text={w.task_instruction} />
      {error && <div className="banner"><ErrorNote error={error} /></div>}
      <div className="editor">
        <div className="editor-top">
          <section className="editor-video" aria-label="Video">
            <VideoGrid ctrl={ctrl} streams={streams} renderOverlay={(s) => <ReadOnlyBoxes ctrl={ctrl} camera={s.camera} items={anno.items} tracks={tracks} selectedId={sel?.id} onSelect={(i) => setSel({ group: 'annotator', id: i })} />} />
            <Transport ctrl={ctrl} />
          </section>
          <aside className="editor-side wide" aria-label="Review">
            <div className="side-head">
              <Tabs
                small
                value={tab}
                onChange={setTab}
                tabs={[
                  { key: 'compare', label: 'Compare', badge: cmp ? cmp.label_diffs.length + cmp.segment_diffs.length : undefined, tone: 'amber' },
                  { key: 'annotation', label: 'Annotation' },
                  { key: 'machine', label: 'Machine', badge: machineFindings || undefined, tone: 'violet' },
                  { key: 'findings', label: 'Findings & verdict', badge: findings.length || undefined, tone: 'red' },
                ]}
              />
            </div>
            <div className="side-body">
              {tab === 'compare' && (
                <div>
                  <h3>Annotation vs your independent pass</h3>
                  {!blind && <p className="note note-info">This is a re-review after rework: there is no new blind pass, so there is nothing to compare. Check that your earlier findings were addressed.</p>}
                  {blind && cmp && (
                    <DiffList
                      labelDiffs={cmp.label_diffs}
                      segmentDiffs={cmp.segment_diffs}
                      fields={fields}
                      summary={cmp}
                      onField={(d) => targetField(d.field)}
                      onSegment={(d) => {
                        ctrl.seek(d.start);
                        if (d.annotator_item) setSel({ group: 'annotator', id: d.annotator_item });
                        else if (d.reviewer_item) setSel({ group: 'blind', id: d.reviewer_item });
                      }}
                    />
                  )}
                  {blind && <EpisodeFieldsView fields={fields} title="Annotator" values={anno.episode_labels} other={blind.episode_labels} otherTitle="You (blind)" diffKeys={new Set((cmp?.label_diffs || []).map((d) => d.field))} />}
                </div>
              )}
              {tab === 'annotation' && (
                <div>
                  <h3>Episode fields <span className="muted small">revision {w.annotation!.revision_no}</span></h3>
                  <EpisodeFieldsView fields={fields} values={anno.episode_labels} onPick={targetField} />
                  <h3>Items ({anno.items.length})</h3>
                  <ul className="item-list">
                    {[...anno.items].sort((a, b) => itemStart(a) - itemStart(b)).map((it) => (
                      <li key={it.id} className={sel?.id === it.id ? 'sel' : ''}>
                        <button type="button" onClick={() => { setSel({ group: 'annotator', id: it.id }); ctrl.seek(itemStart(it)); }}>
                          <span className="grow">{describeItem(it, tracks)}{it.text && it.label ? <span className="muted"> — {it.text}</span> : null}</span>
                          <span className="mono muted">{fmtTime(itemStart(it))}{RANGE_TYPES.has(it.type) ? `–${fmtTime(itemEnd(it))}` : ''}</span>
                        </button>
                      </li>
                    ))}
                    {!anno.items.length && <li className="muted">The annotation has no items.</li>}
                  </ul>
                  {selItem && <p><button className="btn" onClick={() => targetItem(selItem.id)}>Add finding on “{describeItem(selItem, tracks)}”</button></p>}
                </div>
              )}
              {tab === 'machine' && (
                <div>
                  <p className="muted small">Automated reviews of this exact revision. They inform your review; they do not decide it.</p>
                  {w.machine_reviews.map((r) => <ReviewCard key={r.id} r={r} items={anno.items} tracks={tracks} onSeek={seekFinding} />)}
                  {!w.machine_reviews.length && <p className="muted">No machine reviews were recorded for this revision.</p>}
                </div>
              )}
              {tab === 'findings' && (
                <div>
                  <h3>Your findings ({findings.length})</h3>
                  <ul className="finding-list">
                    {findings.map((f, i) => <FindingRow key={i} f={f} items={anno.items} tracks={tracks} onSeek={seekFinding} onRemove={() => setFindings((l) => l.filter((_, k) => k !== i))} />)}
                    {!findings.length && <li className="muted small">None yet. Approving without findings is fine when the annotation is correct.</li>}
                  </ul>
                  <fieldset className="finding-form">
                    <legend>Add a finding</legend>
                    <div className="field">
                      <span className="field-label">About</span>
                      <div className="seg">
                        <button type="button" className={form.target_type === 'episode' ? 'on' : ''} onClick={() => setForm((f) => ({ ...f, target_type: 'episode', target_ref: null }))}>Episode</button>
                        <button type="button" className={form.target_type === 'field' ? 'on' : ''} onClick={() => targetField(form.target_type === 'field' && form.target_ref ? form.target_ref : fields[0]?.key || '')} disabled={!fields.length}>Field</button>
                        <button type="button" className={form.target_type === 'item' ? 'on' : ''} disabled={!selItem && form.target_type !== 'item'} onClick={() => selItem && targetItem(selItem.id)} title={selItem ? undefined : 'Select an item on the timeline first'}>
                          Selected item
                        </button>
                      </div>
                      {form.target_type === 'field' && (
                        <select aria-label="Field" value={form.target_ref || ''} onChange={(e) => targetField(e.target.value)}>
                          {fields.map((f) => <option key={f.key} value={f.key}>{f.label || f.key}</option>)}
                        </select>
                      )}
                      {form.target_type === 'item' && <span className="field-hint">{tgtItem ? describeItem(tgtItem, tracks) : form.target_ref}{selItem && selItem.id !== form.target_ref && <> · <button className="link" onClick={() => targetItem(selItem.id)}>use current selection</button></>}</span>}
                      {form.target_type !== 'item' && !selItem && <span className="field-hint">To target an item, click it on the timeline.</span>}
                    </div>
                    <div className="row3">
                      <label className="field">
                        <span className="field-label">Kind</span>
                        <select value={form.kind} onChange={(e) => setForm((f) => ({ ...f, kind: e.target.value as FindingKind }))}>
                          {(['reject', 'correction', 'flag', 'uncertain', 'approve'] as const).map((k) => <option key={k}>{k}</option>)}
                        </select>
                      </label>
                      <label className="field">
                        <span className="field-label">Severity</span>
                        <select value={form.severity} onChange={(e) => setForm((f) => ({ ...f, severity: e.target.value as Severity }))}>
                          {(['critical', 'major', 'minor', 'info'] as const).map((k) => <option key={k}>{k}</option>)}
                        </select>
                      </label>
                      <label className="field">
                        <span className="field-label">Category</span>
                        <input list="finding-cats" value={form.category} onChange={(e) => setForm((f) => ({ ...f, category: e.target.value }))} />
                        <datalist id="finding-cats">{CATEGORIES.map((c) => <option key={c} value={c} />)}</datalist>
                      </label>
                    </div>
                    {form.kind === 'correction' && form.target_type === 'field' && (
                      <label className="field">
                        <span className="field-label">Corrected value</span>
                        {tgtField?.type === 'enum' ? (
                          <select value={corr.value} onChange={(e) => setCorr((c) => ({ ...c, value: e.target.value }))}>
                            <option value="">— choose —</option>
                            {(tgtField.options || []).map((o) => <option key={o}>{o}</option>)}
                          </select>
                        ) : tgtField?.type === 'bool' ? (
                          <select value={corr.value} onChange={(e) => setCorr((c) => ({ ...c, value: e.target.value }))}>
                            <option value="">— choose —</option><option value="true">Yes</option><option value="false">No</option>
                          </select>
                        ) : (
                          <input type={tgtField?.type === 'number' ? 'number' : 'text'} value={corr.value} onChange={(e) => setCorr((c) => ({ ...c, value: e.target.value }))} />
                        )}
                      </label>
                    )}
                    {form.kind === 'correction' && form.target_type === 'item' && tgtItem && (
                      <div className="corr-box">
                        <label className="check"><input type="checkbox" checked={corr.del} onChange={(e) => setCorr((c) => ({ ...c, del: e.target.checked }))} /> The item should be deleted</label>
                        {!corr.del && (
                          <div className="row3">
                            <label className="field">
                              <span className="field-label">Label</span>
                              {tracks.find((t) => t.key === tgtItem.track)?.labels?.length ? (
                                <select value={corr.label} onChange={(e) => setCorr((c) => ({ ...c, label: e.target.value }))}>
                                  {tracks.find((t) => t.key === tgtItem.track)!.labels!.map((l) => <option key={l}>{l}</option>)}
                                </select>
                              ) : <input value={corr.label} onChange={(e) => setCorr((c) => ({ ...c, label: e.target.value }))} />}
                            </label>
                            {RANGE_TYPES.has(tgtItem.type) && (
                              <>
                                <label className="field"><span className="field-label">Start (s)</span><input type="number" step={0.001} value={corr.start} onChange={(e) => setCorr((c) => ({ ...c, start: e.target.value }))} /></label>
                                <label className="field"><span className="field-label">End (s)</span><input type="number" step={0.001} value={corr.end} onChange={(e) => setCorr((c) => ({ ...c, end: e.target.value }))} /></label>
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                    {form.kind === 'correction' && form.target_type === 'episode' && <p className="note note-info">A correction must target a field or an item.</p>}
                    <label className="field">
                      <span className="field-label">Rationale <span className="req">*</span></span>
                      <textarea rows={3} value={form.rationale} onChange={(e) => setForm((f) => ({ ...f, rationale: e.target.value }))} placeholder="What is wrong (or right), and what in the video shows it?" />
                    </label>
                    <div className="field">
                      <span className="field-label">Evidence</span>
                      <div className="evidence">
                        <span className="mono">{form.start_s == null ? 'no time range' : `${fmtTime(form.start_s)} – ${fmtTime(form.end_s ?? form.start_s)}`}</span>
                        <button type="button" className="btn small" onClick={() => setForm((f) => ({ ...f, start_s: round3(time), end_s: f.end_s != null && f.end_s >= time ? f.end_s : round3(time) }))}>Start = playhead</button>
                        <button type="button" className="btn small" onClick={() => setForm((f) => ({ ...f, end_s: round3(time), start_s: f.start_s != null && f.start_s <= time ? f.start_s : round3(time) }))}>End = playhead</button>
                        {selItem && <button type="button" className="btn small" onClick={() => setForm((f) => ({ ...f, start_s: round3(itemStart(selItem)), end_s: round3(itemEnd(selItem)) }))}>From selection</button>}
                        {form.start_s != null && <button type="button" className="btn small ghost" onClick={() => setForm((f) => ({ ...f, start_s: null, end_s: null }))}>Clear</button>}
                      </div>
                    </div>
                    <div className="row2">
                      <label className="field">
                        <span className="field-label">Camera</span>
                        <select value={form.stream || ''} onChange={(e) => setForm((f) => ({ ...f, stream: e.target.value || null }))}>
                          <option value="">— not specific —</option>
                          {streams.map((s) => <option key={s.id} value={s.camera}>{s.camera}</option>)}
                        </select>
                      </label>
                      <label className="field">
                        <span className="field-label">Confidence (0–1)</span>
                        <input type="number" min={0} max={1} step={0.05} value={form.confidence ?? ''} onChange={(e) => setForm((f) => ({ ...f, confidence: e.target.value === '' ? null : Math.min(1, Math.max(0, Number(e.target.value))) }))} />
                      </label>
                    </div>
                    {formError && <p className="note note-error" role="alert">{formError}</p>}
                    <button type="button" className="btn" onClick={addFinding}>Add finding</button>
                  </fieldset>
                  <fieldset className="finding-form">
                    <legend>Verdict</legend>
                    <div className="seg" role="radiogroup" aria-label="Verdict">
                      {(['approve', 'reject', 'uncertain'] as const).map((v) => (
                        <button key={v} type="button" role="radio" aria-checked={verdict === v} className={verdict === v ? `on v-${v}` : ''} onClick={() => setVerdict(v)}>{v}</button>
                      ))}
                    </div>
                    {needsReason && <p className="note note-error">A reject verdict needs at least one reject or correction finding explaining why.</p>}
                    <label className="field">
                      <span className="field-label">Summary</span>
                      <textarea rows={2} value={summary} onChange={(e) => setSummary(e.target.value)} />
                    </label>
                    <label className="field">
                      <span className="field-label">Overall confidence (0–1, optional)</span>
                      <input type="number" min={0} max={1} step={0.05} value={confidence} onChange={(e) => setConfidence(e.target.value)} />
                    </label>
                    <button className="btn primary" disabled={!verdict || busy} onClick={() => setConfirm(true)}>Submit review</button>
                  </fieldset>
                </div>
              )}
            </div>
          </aside>
        </div>
        <Timeline
          ctrl={ctrl}
          tracks={tracks}
          groups={[
            { key: 'annotator', title: `Annotator · rev ${w.annotation!.revision_no}`, items: anno.items },
            ...(blind ? [{ key: 'blind', title: 'Your independent pass', items: blind.items, tracks: w.compare_tracks, hideEmpty: false }] : []),
          ]}
          selected={sel}
          onSelect={setSel}
          telemetry={telemetry}
          highlights={highlights}
          highlightsTitle="Diffs / evidence"
        />
      </div>
      {confirm && (
        <Confirm title={`Submit review: ${verdict}?`} confirmLabel="Submit review" danger={verdict === 'reject'} busy={busy} onConfirm={submit} onClose={() => setConfirm(false)}>
          <p>Your verdict and {findings.length} finding(s) are recorded with your identity and cannot be edited. The episode is then routed automatically (approval, rework or adjudication) according to the project policy.</p>
          {needsReason && <p className="note note-error">A reject verdict needs at least one reject or correction finding; the server will refuse this.</p>}
        </Confirm>
      )}
    </div>
  );
}
