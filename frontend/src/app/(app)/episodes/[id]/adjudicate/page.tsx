'use client';
import { useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { ApiError, post, toApiError } from '@/lib/api';
import { useApi } from '@/lib/useApi';
import type { Adjudication, AdjudicationWorkspace, AnnoPayload, EpisodeDetail, Finding, Issue } from '@/lib/types';
import { emptyPayload, normalizePayload } from '@/lib/anno';
import { fmtDate, humanize } from '@/lib/format';
import AnnotationEditor from '@/components/AnnotationEditor';
import { Transport, VideoGrid } from '@/components/Player';
import Timeline, { Highlight, TimelineSel } from '@/components/Timeline';
import { EpisodeFieldsView } from '@/components/EpisodeFields';
import { DiffList } from '@/components/Diffs';
import { ReadOnlyBoxes, ReviewCard, TaskInstruction, WorkspaceHeader, useEpisodeMedia, useTransportKeys } from '@/components/Workspace';
import { Chip, Confirm, ErrorNote, ErrorState, IssueList, Loading, StateChip, Tabs } from '@/components/ui';

type Decision = 'accept_annotator' | 'accept_reviewer' | 'corrected' | 'indeterminate' | 'return_for_rework';
const DECISIONS: { key: Decision; label: string; help: string; tone?: string }[] = [
  { key: 'accept_annotator', label: 'Accept annotator', help: 'The annotator’s revision is correct and becomes the approved annotation.' },
  { key: 'accept_reviewer', label: 'Accept reviewer', help: 'The reviewer’s proposal (their labels, segments and corrections applied to the annotation) becomes the approved annotation.' },
  { key: 'corrected', label: 'Corrected…', help: 'Neither side is fully right: edit a corrected annotation yourself, starting from either side.' },
  { key: 'indeterminate', label: 'Indeterminate', help: 'The video does not allow a reliable answer. The episode is excluded as indeterminate.' },
  { key: 'return_for_rework', label: 'Return for rework', help: 'Send the episode back to the annotator with your rationale.' },
];

export default function AdjudicatePage() {
  const { id } = useParams<{ id: string }>();
  const media = useEpisodeMedia(id);
  const ws = useApi<AdjudicationWorkspace>(`/api/episodes/${id}/adjudication`);
  const [done, setDone] = useState<{ state: string; decision: string } | null>(null);

  if ((media.ep.loading && !media.ep.data) || (ws.loading && !ws.data)) return <Loading label="Loading adjudication…" />;
  if (media.ep.error && !media.ep.data) return <ErrorState error={media.ep.error} onRetry={media.ep.reload} what="the episode" />;
  if (ws.error && !ws.data) return <ErrorState error={ws.error} onRetry={ws.reload} what="the adjudication" needRole="adjudicator (or admin, read-only)" />;
  if (!media.ep.data || !ws.data) return null;
  const ep = media.ep.data;
  const w = ws.data;

  if (done) {
    return (
      <div className="ws">
        <WorkspaceHeader ep={ep} mode="Adjudicate" />
        <div className="state-box ok" role="status">
          <strong>Decision recorded: {humanize(done.decision)}</strong>
          <p>The server confirmed the decision. The episode is now <StateChip state={done.state} />.</p>
          <p><Link className="btn primary" href="/">Back to my work</Link> <Link className="btn" href={`/episodes/${id}`}>View episode</Link></p>
        </div>
        <History list={w.history} />
      </div>
    );
  }
  if (!w.open) {
    return (
      <div className="ws scroll">
        <WorkspaceHeader ep={ep} mode="Adjudicate" />
        <div className="state-box">
          <strong>No open adjudication</strong>
          <p>This episode is <StateChip state={w.episode_state} /> and has no dispute waiting for a decision.</p>
          <Link className="btn" href={`/episodes/${id}`}>View episode</Link>
        </div>
        <History list={w.history} />
      </div>
    );
  }
  return (
    <OpenCase
      id={id}
      ep={ep}
      w={w}
      adj={w.open}
      media={media}
      onResolved={(r) => {
        setDone(r);
        void ws.reload();
        void media.ep.reload();
      }}
    />
  );
}

function History({ list }: { list: Adjudication[] }) {
  if (!list.length) return null;
  return (
    <section className="panel">
      <h2>Past adjudications</h2>
      <table className="table">
        <thead><tr><th>Resolved</th><th>Decision</th><th>Reasons</th><th>Adjudicator</th><th>Rationale</th></tr></thead>
        <tbody>
          {list.map((a) => (
            <tr key={a.id}>
              <td>{fmtDate(a.resolved_at)}</td>
              <td><Chip tone="teal">{humanize(a.decision)}</Chip></td>
              <td>{a.reasons.map((r) => humanize(r)).join(', ')}</td>
              <td>{a.adjudicator?.display_name || a.adjudicator?.email || '–'}</td>
              <td>{a.rationale}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function OpenCase({ id, ep, w, adj, media, onResolved }: {
  id: string; ep: EpisodeDetail; w: AdjudicationWorkspace; adj: Adjudication; media: ReturnType<typeof useEpisodeMedia>; onResolved: (r: { state: string; decision: string }) => void;
}) {
  const { ctrl, streams, telemetry } = media;
  const canDecide = ep.capabilities.includes('adjudicate');
  const tracks = w.schema.tracks || [];
  const fields = w.schema.episode_fields || [];
  const annotator = useMemo(() => adj.annotator_revision?.payload || emptyPayload(), [adj]);
  const proposal = useMemo(() => adj.reviewer_proposal || emptyPayload(), [adj]);
  const dis = adj.disagreement || {};
  const labelDiffs = dis.label_diffs || [];
  const segDiffs = dis.segment_diffs || [];
  const machineCritical = Array.isArray(dis.machine_critical) ? dis.machine_critical : [];

  const [mode, setMode] = useState<'compare' | 'correct'>('compare');
  const [seed, setSeed] = useState<'annotator' | 'reviewer'>('annotator');
  const [editorKey, setEditorKey] = useState(0);
  const corrected = useRef<AnnoPayload | null>(null);
  const [tab, setTab] = useState('dispute');
  const [sel, setSel] = useState<TimelineSel | null>(null);
  const [decision, setDecision] = useState<Decision | null>(null);
  const [rationale, setRationale] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [issues, setIssues] = useState<Issue[] | undefined>(undefined);
  useTransportKeys(ctrl, mode === 'compare');

  const rationaleOk = rationale.trim().length >= 10;

  function startCorrection(from: 'annotator' | 'reviewer') {
    setSeed(from);
    corrected.current = normalizePayload(from === 'annotator' ? annotator : proposal);
    setEditorKey((k) => k + 1);
    setIssues(undefined);
    setDecision('corrected');
    setMode('correct');
  }
  async function resolve() {
    if (!decision || busy) return;
    setBusy(true);
    setError(null);
    try {
      const body: Record<string, unknown> = { decision, rationale: rationale.trim() };
      if (decision === 'corrected') body.corrected_payload = corrected.current;
      const r = await post<{ state: string; adjudication: Adjudication }>(`/api/episodes/${id}/adjudication/resolve`, body);
      setConfirm(false);
      onResolved({ state: r.state, decision });
    } catch (e) {
      const err = toApiError(e);
      setError(err);
      if (err.issues.length) setIssues(err.issues);
      setConfirm(false);
    } finally {
      setBusy(false);
    }
  }

  const highlights = useMemo<Highlight[]>(() => [
    ...segDiffs.map((d, i) => ({ key: `d${i}`, start: d.start, end: d.end, label: `Difference (${d.kind}) on ${d.track}`, tone: 'amber' as const })),
    ...(adj.reviews || []).flatMap((r, ri) => r.findings.filter((f) => f.start_s != null).map((f, i) => ({ key: `r${ri}-${i}`, start: f.start_s!, end: f.end_s ?? f.start_s!, label: `${r.reviewer_type}: ${f.rationale}`, tone: r.reviewer_type === 'human' ? ('red' as const) : ('violet' as const) }))),
  ], [segDiffs, adj.reviews]);
  const seekFinding = (f: Finding) => {
    if (f.target_type === 'item' && f.target_ref) setSel({ group: 'annotator', id: f.target_ref });
    if (f.start_s != null) ctrl.seek(f.start_s);
  };

  const decisionPanel = (
    <div className="decision">
      <h3>Decision</h3>
      {!canDecide && <p className="note note-info">You can inspect this dispute as a project admin, but only an adjudicator (who neither annotated nor reviewed the episode) can decide it.</p>}
      <div className="decision-opts" role="radiogroup" aria-label="Decision">
        {DECISIONS.map((d) => (
          <button
            key={d.key}
            type="button"
            role="radio"
            aria-checked={decision === d.key}
            className={`decision-opt${decision === d.key ? ' on' : ''}`}
            disabled={!canDecide || busy}
            onClick={() => {
              if (d.key === 'corrected') {
                if (mode !== 'correct') startCorrection('reviewer');
                else setDecision('corrected');
              } else {
                setDecision(d.key);
              }
            }}
            title={d.help}
          >
            {d.label}
          </button>
        ))}
      </div>
      {decision && <p className="muted small">{DECISIONS.find((d) => d.key === decision)!.help}</p>}
      {decision === 'corrected' && mode === 'correct' && (
        <p className="small">
          Editing a corrected annotation seeded from the <strong>{seed === 'annotator' ? 'annotator’s revision' : 'reviewer’s proposal'}</strong>.{' '}
          <button className="link" onClick={() => startCorrection(seed === 'annotator' ? 'reviewer' : 'annotator')}>Start over from the {seed === 'annotator' ? 'reviewer’s proposal' : 'annotator’s revision'}</button>
          {' · '}
          <button className="link" onClick={() => { setMode('compare'); setDecision(null); }}>Discard and go back to comparison</button>
        </p>
      )}
      <label className="field">
        <span className="field-label">Rationale <span className="req">*</span> <span className="muted">(at least 10 characters; recorded in the audit trail)</span></span>
        <textarea rows={3} value={rationale} disabled={!canDecide} onChange={(e) => setRationale(e.target.value)} placeholder="What does the video show, and why does that settle the dispute?" />
      </label>
      <ErrorNote error={error} />
      <button className="btn primary" disabled={!canDecide || !decision || !rationaleOk || busy} onClick={() => setConfirm(true)}>
        Record decision
      </button>
      {decision && !rationaleOk && <span className="field-hint err"> Rationale is too short.</span>}
    </div>
  );

  const disputeTab = (
    <div>
      <h3>Why this needs adjudication</h3>
      <p className="chip-row">{adj.reasons.map((r) => <Chip key={r} tone="amber">{humanize(r)}</Chip>)}</p>
      <DiffList
        labelDiffs={labelDiffs}
        segmentDiffs={segDiffs}
        fields={fields}
        onSegment={(d) => {
          ctrl.seek(d.start);
          if (d.annotator_item) setSel({ group: 'annotator', id: d.annotator_item });
          else if (d.reviewer_item) setSel({ group: 'reviewer', id: d.reviewer_item });
        }}
      />
      {machineCritical.length > 0 && (
        <>
          <h3>Machine-reported critical findings</h3>
          <ul className="finding-list">
            {machineCritical.map((m, i) => {
              const f = m as Partial<Finding> & { message?: string; reviewer?: string };
              return (
                <li key={i} className="finding">
                  <div className="finding-body">{f.rationale || f.message || JSON.stringify(m)}</div>
                  {typeof f.start_s === 'number' && <div className="finding-foot"><button className="btn small" onClick={() => ctrl.seek(f.start_s as number)}>▶ seek</button></div>}
                </li>
              );
            })}
          </ul>
        </>
      )}
      <h3>Episode fields</h3>
      <EpisodeFieldsView fields={fields} title="Annotator" values={annotator.episode_labels} other={proposal.episode_labels} otherTitle="Reviewer proposal" diffKeys={new Set(labelDiffs.map((d) => d.field))} />
    </div>
  );
  const reviewsTab = (
    <div>
      {(adj.reviews || []).map((r) => <ReviewCard key={r.id} r={r} items={annotator.items} tracks={tracks} onSeek={seekFinding} />)}
      {!(adj.reviews || []).length && <p className="muted">No reviews recorded.</p>}
    </div>
  );
  const historyTab = w.history.length ? (
    <ul className="finding-list">
      {w.history.map((a) => (
        <li key={a.id} className="finding">
          <div className="finding-head"><Chip tone="teal">{humanize(a.decision)}</Chip><span className="muted small">{fmtDate(a.resolved_at)} · {a.adjudicator?.display_name || '–'}</span></div>
          <div className="finding-body">{a.rationale}</div>
        </li>
      ))}
    </ul>
  ) : <p className="muted">No earlier adjudications on this episode.</p>;

  const reviewCount = (adj.reviews || []).length;
  const header = (
    <>
      <WorkspaceHeader
        ep={ep}
        mode={mode === 'correct' ? 'Adjudicate · corrected annotation' : 'Adjudicate'}
        status={<span className="save-state">{adj.reasons.map((r) => humanize(r)).join(' · ')}</span>}
      />
      <TaskInstruction text={w.task_instruction} />
    </>
  );
  const confirmDlg = confirm && decision && (
    <Confirm title={`Record decision: ${DECISIONS.find((d) => d.key === decision)!.label.replace('…', '')}?`} confirmLabel="Record decision" busy={busy} onConfirm={resolve} onClose={() => setConfirm(false)}>
      <p>{DECISIONS.find((d) => d.key === decision)!.help}</p>
      <p>The decision and your rationale are final and are recorded in the audit trail.</p>
      <blockquote className="quote">{rationale.trim()}</blockquote>
    </Confirm>
  );

  if (mode === 'correct') {
    return (
      <div className="ws">
        {header}
        <AnnotationEditor
          key={editorKey}
          ctrl={ctrl}
          schema={w.schema}
          streams={streams}
          telemetry={telemetry}
          initialPayload={corrected.current || emptyPayload()}
          onChange={(p) => {
            corrected.current = p;
          }}
          issues={issues}
          groupTitle="Corrected annotation (yours)"
          referenceGroups={[
            { key: 'annotator', title: 'Annotator (reference)', items: annotator.items, hideEmpty: true },
            { key: 'reviewer', title: 'Reviewer proposal (reference)', items: proposal.items, hideEmpty: true },
          ]}
          highlights={highlights}
          highlightsTitle="Diffs / evidence"
          initialTab="decision"
          extraTabs={[
            { key: 'decision', label: 'Decision', render: () => decisionPanel },
            { key: 'dispute', label: 'Dispute', badge: labelDiffs.length + segDiffs.length || undefined, tone: 'amber', render: () => disputeTab },
            { key: 'reviews', label: 'Reviews', badge: reviewCount || undefined, render: () => reviewsTab },
          ]}
        />
        {confirmDlg}
      </div>
    );
  }

  return (
    <div className="ws">
      {header}
      <div className="editor">
        <div className="editor-top">
          <section className="editor-video" aria-label="Video">
            <VideoGrid ctrl={ctrl} streams={streams} renderOverlay={(s) => <ReadOnlyBoxes ctrl={ctrl} camera={s.camera} items={sel?.group === 'reviewer' ? proposal.items : annotator.items} tracks={tracks} selectedId={sel?.id} />} />
            <Transport ctrl={ctrl} />
          </section>
          <aside className="editor-side wide" aria-label="Adjudication">
            <div className="side-head">
              <Tabs
                small
                value={tab}
                onChange={setTab}
                tabs={[
                  { key: 'dispute', label: 'Dispute', badge: labelDiffs.length + segDiffs.length || undefined, tone: 'amber' },
                  { key: 'reviews', label: 'Reviews', badge: reviewCount || undefined },
                  { key: 'decision', label: 'Decision' },
                  { key: 'history', label: 'History', badge: w.history.length || undefined },
                ]}
              />
            </div>
            <div className="side-body">
              {tab === 'dispute' && disputeTab}
              {tab === 'reviews' && reviewsTab}
              {tab === 'decision' && (
                <>
                  {decisionPanel}
                  {canDecide && (
                    <p className="small muted">
                      For “Corrected”, start from: <button className="link" onClick={() => startCorrection('annotator')}>annotator’s revision</button> · <button className="link" onClick={() => startCorrection('reviewer')}>reviewer’s proposal</button>
                    </p>
                  )}
                  {issues && issues.length > 0 && <IssueList issues={issues} onPick={(i) => i.start != null && ctrl.seek(i.start)} />}
                </>
              )}
              {tab === 'history' && historyTab}
            </div>
          </aside>
        </div>
        <Timeline
          ctrl={ctrl}
          tracks={tracks}
          groups={[
            { key: 'annotator', title: `Annotator · rev ${adj.annotator_revision?.revision_no ?? ''}`, items: annotator.items },
            { key: 'reviewer', title: 'Reviewer proposal', items: proposal.items },
          ]}
          selected={sel}
          onSelect={setSel}
          telemetry={telemetry}
          highlights={highlights}
          highlightsTitle="Diffs / evidence"
        />
      </div>
      {confirmDlg}
    </div>
  );
}
