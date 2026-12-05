'use client';
import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { patch, post } from '@/lib/api';
import { useAction, useApi } from '@/lib/useApi';
import type { AuditEvent, Batch, Dashboard, EpisodeRow, ExportJob, Member } from '@/lib/types';
import { useCurrentProject } from '@/components/AppShell';
import AuditTable from '@/components/AuditTable';
import EpisodeUpload from '@/components/EpisodeUpload';
import QADashboard from '@/components/QADashboard';
import { Chip, Confirm, Empty, ErrorNote, ErrorState, Field, Loading, Modal, PageHeader, StateChip, StateCounts, Tabs } from '@/components/ui';
import { fmtBytes, fmtDate, fmtDur, short } from '@/lib/format';

const TABS = ['episodes', 'qa', 'exports', 'sharing', 'audit'] as const;
type Tab = (typeof TABS)[number];
const BUSY_STATES = new Set(['ingested', 'validating', 'submitted']);

export default function BatchPage() {
  const { id } = useParams<{ id: string }>();
  const batch = useApi<Batch>(`/api/batches/${id}`, { pollMs: 8000 });
  useCurrentProject(batch.data?.project_id);
  const [tab, setTab] = useState<Tab>('episodes');
  useEffect(() => {
    const h = window.location.hash.slice(1) as Tab;
    if (TABS.includes(h)) setTab(h);
  }, []);
  const pick = (k: string) => {
    setTab(k as Tab);
    window.history.replaceState(null, '', `#${k}`);
  };

  if (batch.loading && !batch.data) return <Loading />;
  if (batch.error && !batch.data) return <ErrorState error={batch.error} onRetry={batch.reload} what="the batch" />;
  if (!batch.data) return null;
  const b = batch.data;
  const isAdmin = !!b.roles?.includes('admin');
  if (!isAdmin) {
    return (
      <div className="page">
        <PageHeader title={b.name} crumbs={<Link href={`/projects/${b.project_id}`}>Project</Link>} sub={<StateChip state={b.status} />} />
        <div className="state-box error" role="alert">
          <strong>Permission denied</strong>
          <p>Batch management requires the admin role on this project.</p>
          <p>
            {b.roles?.includes('customer') ? <Link className="btn primary" href={`/reports/batches/${b.id}`}>Open the shared report</Link> : <Link className="btn" href="/">Go to my work</Link>}
          </p>
        </div>
      </div>
    );
  }
  return (
    <div className="page">
      <PageHeader
        crumbs={<><Link href="/projects">Projects</Link> / <Link href={`/projects/${b.project_id}`}>Project</Link></>}
        title={b.name}
        sub={<><StateChip state={b.status} /> <StateCounts counts={b.episode_counts} /></>}
      />
      <Tabs
        value={tab}
        onChange={pick}
        tabs={[
          { key: 'episodes', label: 'Episodes', badge: Object.values(b.episode_counts || {}).reduce((a, n) => a + n, 0) },
          { key: 'qa', label: 'QA dashboard' },
          { key: 'exports', label: 'Exports' },
          { key: 'sharing', label: 'Sharing', badge: b.shared_with_customers ? 'on' : undefined, tone: 'green' },
          { key: 'audit', label: 'Audit' },
        ]}
      />
      {tab === 'episodes' && <EpisodesTab batch={b} onChanged={batch.reload} />}
      {tab === 'qa' && <QaTab batch={b} onChanged={batch.reload} />}
      {tab === 'exports' && <ExportsTab batch={b} />}
      {tab === 'sharing' && <SharingTab batch={b} onChanged={batch.reload} />}
      {tab === 'audit' && <AuditTab batch={b} />}
    </div>
  );
}

// ------------------------------------------------------------------ episodes
function EpisodesTab({ batch, onChanged }: { batch: Batch; onChanged: () => void }) {
  const eps = useApi<EpisodeRow[]>(`/api/batches/${batch.id}/episodes`, { pollMs: 3000, pollWhile: (d) => d.some((e) => BUSY_STATES.has(e.state) || AGENT_ACTIVE.has(e.agent_run?.status || '')) });
  const members = useApi<Member[]>(`/api/projects/${batch.project_id}/members`);
  const [upload, setUpload] = useState<EpisodeRow | 'new' | null>(null);
  const [assign, setAssign] = useState<EpisodeRow | null>(null);
  const [bulk, setBulk] = useState(false);
  const [filter, setFilter] = useState('');
  const [retryId, setRetryId] = useState<string | null>(null);
  const retry = useAction(async (epId: string) => {
    setRetryId(epId);
    await post(`/api/episodes/${epId}/ingest`);
    await eps.reload();
    onChanged();
  });
  const discard = useAction(async (assetId: string) => {
    await post(`/api/uploads/${assetId}/discard`);
    await eps.reload();
    onChanged();
  });
  const refresh = () => {
    void eps.reload();
    onChanged();
  };
  const canAdd = batch.status === 'open' || batch.status === 'rework';
  const rows = (eps.data || []).filter((e) => !filter || e.state === filter);
  const states = [...new Set((eps.data || []).map((e) => e.state))];
  // gods can be given any work (the server agrees), so they are offered alongside the role holders
  const annotators = (members.data || []).filter((m) => (m.roles.includes('annotator') || m.is_god) && m.is_active);
  const reviewers = (members.data || []).filter((m) => (m.roles.includes('reviewer') || m.is_god) && m.is_active);
  const adjudicators = (members.data || []).filter((m) => (m.roles.includes('adjudicator') || m.is_god) && m.is_active);

  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Episodes</h2>
        <div className="page-actions">
          <label className="inline-field">
            <span className="sr-only">Filter by state</span>
            <select value={filter} onChange={(e) => setFilter(e.target.value)}>
              <option value="">All states</option>
              {states.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </label>
          <button className="btn" onClick={() => setBulk(true)} disabled={!eps.data?.length}>Bulk assign…</button>
          <button className="btn primary" onClick={() => setUpload('new')} disabled={!canAdd} title={canAdd ? undefined : `The batch is ${batch.status}; episodes can no longer be added`}>New episode</button>
        </div>
      </div>
      <ErrorNote error={retry.error} />
      <ErrorNote error={discard.error} />
      {eps.loading && !eps.data && <Loading />}
      {eps.error && !eps.data && <ErrorState error={eps.error} onRetry={eps.reload} what="episodes" />}
      {eps.data && eps.data.length === 0 && (
        <Empty title="No episodes in this batch" action={canAdd ? <button className="btn primary" onClick={() => setUpload('new')}>Upload the first episode</button> : undefined}>
          An episode is one robot run: one video per camera plus optional telemetry.
        </Empty>
      )}
      {eps.data && eps.data.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Episode</th><th>State</th><th className="right">Length</th><th>Annotator</th><th>Reviewer</th><th>Adjudicator</th><th>Updated</th><th /></tr></thead>
            <tbody>
              {rows.map((e) => {
                const canAssign = ['ready', 'assigned', 'annotating', 'rework', 'submitted', 'independent_review', 'adjudication'].includes(e.state);
                return (
                  <tr key={e.id}>
                    <td>
                      <Link href={`/episodes/${e.id}`}><strong>{e.name}</strong></Link>
                      {e.rework_count > 0 && <> <Chip tone="orange">rework ×{e.rework_count}</Chip></>}
                      {(e.ingest_errors || []).length > 0 && (
                        <ul className="ingest-errors" role="alert">
                          {e.ingest_errors!.map((x, i) => (
                            <li key={i}>
                              <span className="mono small">{x.code}</span> {x.message}
                              {(x as { asset_id?: string }).asset_id && (
                                <> <button className="btn small" disabled={discard.busy}
                                  onClick={() => { if (window.confirm('Detach this upload from the episode? The stored file is kept but will no longer be used.')) void discard.run((x as { asset_id?: string }).asset_id!); }}>
                                  Discard this upload</button></>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </td>
                    <td>
                      <StateChip state={e.state} />{BUSY_STATES.has(e.state) && <span className="spinner small" aria-label="in progress" />}
                      {e.agent_run && <AgentRunNote run={e.agent_run} projectId={batch.project_id} />}
                    </td>
                    <td className="right mono">{fmtDur(e.duration_s)}</td>
                    <td><Who u={e.annotator} /></td>
                    <td><Who u={e.reviewer} /></td>
                    <td><Who u={e.adjudicator} none="anyone with the role" /></td>
                    <td className="muted nowrap">{fmtDate(e.updated_at)}</td>
                    <td className="right nowrap">
                      {e.state === 'ingest_failed' && (
                        <>
                          <button className="btn small" onClick={() => setUpload(e)}>Add media</button>{' '}
                          <button className="btn small" onClick={() => retry.run(e.id)} disabled={retry.busy}>{retry.busy && retryId === e.id ? 'Retrying…' : 'Retry ingestion'}</button>
                        </>
                      )}
                      {e.state === 'ingested' && <button className="btn small" onClick={() => setUpload(e)}>Add media</button>}
                      {canAssign && <button className="btn small" onClick={() => setAssign(e)}>Assign</button>}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {members.error && <p className="muted small">Members could not be loaded ({members.error.message}); assignment is unavailable.</p>}
      {upload && <EpisodeUpload batchId={batch.id} existing={upload === 'new' ? null : upload} onClose={() => { setUpload(null); refresh(); }} onDone={refresh} />}
      {assign && <AssignDialog ep={assign} annotators={annotators} reviewers={reviewers} adjudicators={adjudicators} onClose={() => setAssign(null)} onDone={() => { setAssign(null); refresh(); }} />}
      {bulk && <BulkAssignDialog batch={batch} annotators={annotators} reviewers={reviewers} adjudicators={adjudicators} onClose={() => setBulk(false)} onDone={refresh} />}
    </section>
  );
}

const AGENT_ACTIVE = new Set(['queued', 'running', 'retrying']);
const memberLabel = (m: Member) => (m.agent ? `🤖 ${m.display_name} — AI agent, ${m.agent.model}${m.agent.enabled ? '' : ' (switched off)'}` : `${m.display_name || m.email} (${m.email})`);

function Who({ u, none = 'unassigned' }: { u?: { display_name: string; email: string; is_agent?: boolean } | null; none?: string }) {
  if (!u) return <span className="muted">{none}</span>;
  return <>{u.display_name || u.email}{u.is_agent && <span className="chip tiny tone-teal">AI agent</span>}</>;
}

/** What the AI agent last did on the episode; failures show their reason and link to the activity log. */
function AgentRunNote({ run, projectId }: { run: NonNullable<EpisodeRow['agent_run']>; projectId: string }) {
  const href = `/projects/${projectId}/admin?run=${run.id}#agents`;
  if (AGENT_ACTIVE.has(run.status)) return <div className="under"><span className="chip tone-teal">AI {run.role} {run.status === 'retrying' ? 'retrying' : 'working'}</span><span className="spinner small" aria-label="in progress" /></div>;
  if (run.status === 'failed' || run.status === 'needs_human') {
    return (
      <div className="agent-problem" role="alert">
        <strong>{run.status === 'failed' ? `AI ${run.role} failed` : `AI ${run.role} needs a person`}</strong> <span className="mono small">{run.error_code}</span>
        <div>{run.error}</div>
        <Link href={href}>Open the agent log</Link>
      </div>
    );
  }
  return null;
}

function AssignDialog({ ep, annotators, reviewers, adjudicators, onClose, onDone }: { ep: EpisodeRow; annotators: Member[]; reviewers: Member[]; adjudicators: Member[]; onClose: () => void; onDone: () => void }) {
  const [a, setA] = useState(ep.annotator?.id || '');
  const [r, setR] = useState(ep.reviewer?.id || '');
  const [j, setJ] = useState(ep.adjudicator?.id || '');
  const changedA = a && a !== (ep.annotator?.id || '');
  const changedR = r && r !== (ep.reviewer?.id || '');
  const changedJ = j && j !== (ep.adjudicator?.id || '');
  const save = useAction(async () => {
    await post(`/api/episodes/${ep.id}/assign`, { annotator_id: changedA ? a : null, reviewer_id: changedR ? r : null, adjudicator_id: changedJ ? j : null });
    onDone();
  });
  const same = (a && r && a === r) || (j && (j === a || j === r));
  const all = [...annotators, ...reviewers, ...adjudicators];
  const anyAgent = [a, r, j].some((id) => id && all.find((m) => m.id === id)?.agent);
  return (
    <Modal
      title={`Assign “${ep.name}”`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={save.busy}>Cancel</button>
          <button className="btn primary" onClick={() => save.run()} disabled={save.busy || (!changedA && !changedR && !changedJ) || !!same}>{save.busy ? 'Assigning…' : 'Assign'}</button>
        </>
      }
    >
      <p className="muted small">Episode is <StateChip state={ep.state} />. Annotator, reviewer and adjudicator must be three different people or agents. AI agents (set up under Project admin → AI agents) start working as soon as it is their turn.</p>
      <Field label="Annotator">
        <select value={a} onChange={(e) => setA(e.target.value)}>
          <option value="">— unassigned —</option>
          {annotators.map((m) => <option key={m.id} value={m.id}>{memberLabel(m)}</option>)}
        </select>
      </Field>
      <Field label="Reviewer">
        <select value={r} onChange={(e) => setR(e.target.value)}>
          <option value="">— unassigned —</option>
          {reviewers.map((m) => <option key={m.id} value={m.id}>{memberLabel(m)}</option>)}
        </select>
      </Field>
      <Field label="Adjudicator" hint="Optional. Decides if annotator and reviewer disagree. Left empty, any person with the adjudicator role can resolve it.">
        <select value={j} onChange={(e) => setJ(e.target.value)}>
          <option value="">— anyone with the adjudicator role —</option>
          {adjudicators.map((m) => <option key={m.id} value={m.id}>{memberLabel(m)}</option>)}
        </select>
      </Field>
      {same && <p className="note note-error">Annotator, reviewer and adjudicator must be different from each other.</p>}
      {anyAgent && <p className="note note-info">Assigning starts the AI pipeline for this episode: the agent works when its step comes up, within its spend limit. Progress and failures appear in this list and in the agent log.</p>}
      {!annotators.length && <p className="note note-info">No project member has the annotator role yet. Add roles under Project admin → Members.</p>}
      <ErrorNote error={save.error} />
    </Modal>
  );
}

function BulkAssignDialog({ batch, annotators, reviewers, adjudicators, onClose, onDone }: { batch: Batch; annotators: Member[]; reviewers: Member[]; adjudicators: Member[]; onClose: () => void; onDone: () => void }) {
  const [a, setA] = useState<Set<string>>(new Set());
  const [r, setR] = useState<Set<string>>(new Set());
  const [j, setJ] = useState<Set<string>>(new Set());
  const who = (m: Member) => <>{m.display_name || m.email}{m.agent && <span className="chip tiny tone-teal" title={m.agent.model}>AI agent</span>}</>;
  const anyAgent = [...annotators, ...reviewers, ...adjudicators].some((m) => m.agent && (a.has(m.id) || r.has(m.id) || j.has(m.id)));
  const [only, setOnly] = useState(true);
  const [result, setResult] = useState<{ assigned: number; considered: number; skipped: { episode_id: string; reason: string }[] } | null>(null);
  const run = useAction(async () => {
    const res = await post<{ assigned: number; considered: number; skipped: { episode_id: string; reason: string }[] }>(`/api/batches/${batch.id}/assign`, { annotator_ids: [...a], reviewer_ids: [...r], adjudicator_ids: [...j], only_unassigned: only });
    setResult(res);
    onDone();
  });
  const tog = (set: Set<string>, fn: (s: Set<string>) => void, id: string) => {
    const n = new Set(set);
    if (n.has(id)) n.delete(id);
    else n.add(id);
    fn(n);
  };
  return (
    <Modal
      title="Bulk assign (round-robin)"
      wide
      onClose={onClose}
      footer={result ? <button className="btn primary" onClick={onClose}>Done</button> : (
        <>
          <button className="btn" onClick={onClose} disabled={run.busy}>Cancel</button>
          <button className="btn primary" onClick={() => run.run()} disabled={run.busy || (a.size === 0 && r.size === 0 && j.size === 0)}>{run.busy ? 'Assigning…' : 'Assign round-robin'}</button>
        </>
      )}
    >
      <p className="muted small">Distributes episodes in state “ready” or “assigned” evenly over the ticked people and AI agents. Nobody is given two parts of the same episode.</p>
      <div className="grid3">
        <fieldset className="finding-form">
          <legend>Annotators</legend>
          <ul className="check-list">
            {annotators.map((m) => <li key={m.id}><label className="check"><input type="checkbox" checked={a.has(m.id)} onChange={() => tog(a, setA, m.id)} disabled={!!result} /> {who(m)}</label></li>)}
            {!annotators.length && <li className="muted">Nobody has the annotator role.</li>}
          </ul>
        </fieldset>
        <fieldset className="finding-form">
          <legend>Reviewers</legend>
          <ul className="check-list">
            {reviewers.map((m) => <li key={m.id}><label className="check"><input type="checkbox" checked={r.has(m.id)} onChange={() => tog(r, setR, m.id)} disabled={!!result} /> {who(m)}</label></li>)}
            {!reviewers.length && <li className="muted">Nobody has the reviewer role.</li>}
          </ul>
        </fieldset>
        <fieldset className="finding-form">
          <legend>Adjudicators (optional)</legend>
          <ul className="check-list">
            {adjudicators.map((m) => <li key={m.id}><label className="check"><input type="checkbox" checked={j.has(m.id)} onChange={() => tog(j, setJ, m.id)} disabled={!!result} /> {who(m)}</label></li>)}
            {!adjudicators.length && <li className="muted">Nobody has the adjudicator role.</li>}
          </ul>
        </fieldset>
      </div>
      <label className="check"><input type="checkbox" checked={only} onChange={(e) => setOnly(e.target.checked)} disabled={!!result} /> Only fill empty slots (keep existing assignments)</label>
      {anyAgent && !result && <p className="note note-info">Episodes given to an AI agent start right away and run in the background, each agent within its spend limit.</p>}
      <ErrorNote error={run.error} />
      {result && (
        <div className="note note-ok" role="status">
          Assigned {result.assigned} of {result.considered} eligible episode(s).
          {result.skipped.length > 0 && <ul>{result.skipped.map((s, i) => <li key={i}>episode {short(s.episode_id)}: {s.reason}</li>)}</ul>}
        </div>
      )}
    </Modal>
  );
}

// ------------------------------------------------------------------ QA
function QaTab({ batch, onChanged }: { batch: Batch; onChanged: () => void }) {
  const dash = useApi<Dashboard>(`/api/batches/${batch.id}/dashboard`, { pollMs: 4000, pollWhile: (d) => d.batch.status === 'batch_qa' && !d.pending_result });
  const members = useApi<Member[]>(`/api/projects/${batch.project_id}/members`);
  const [fast, setFast] = useState(0);
  // after "Run": poll quickly until the recorded result shows up
  useEffect(() => {
    if (!fast) return;
    const t = setInterval(() => void dash.reload(), 1500);
    const stop = setTimeout(() => setFast(0), 45000);
    return () => {
      clearInterval(t);
      clearTimeout(stop);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fast]);
  const pendingId = dash.data?.pending_result?.id;
  useEffect(() => {
    if (pendingId) setFast(0);
  }, [pendingId]);
  if (dash.loading && !dash.data) return <Loading label="Computing live metrics…" />;
  if (dash.error && !dash.data) return <ErrorState error={dash.error} onRetry={dash.reload} what="the QA dashboard" needRole="admin" />;
  if (!dash.data) return null;
  return (
    <QADashboard
      dash={dash.data}
      members={members.data}
      onChanged={() => {
        void dash.reload();
        onChanged();
        setFast((n) => n + 1);
      }}
    />
  );
}

// ------------------------------------------------------------------ exports
function ExportsTab({ batch }: { batch: Batch }) {
  const jobs = useApi<ExportJob[]>(`/api/batches/${batch.id}/exports`, { pollMs: 2500, pollWhile: (d) => d.some((j) => j.status !== 'done' && j.status !== 'failed') });
  const final = batch.status === 'accepted' || batch.status === 'exported';
  const [lerobot, setLerobot] = useState(true);
  const [media, setMedia] = useState(false);
  const [provisional, setProvisional] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const req = useAction(async () => {
    await post(`/api/batches/${batch.id}/exports`, { include_media: media, lerobot, allow_provisional: !final && provisional });
    setConfirm(false);
    await jobs.reload();
  });
  return (
    <section className="panel">
      <h2>Exports</h2>
      <div className="export-form">
        <label className="check"><input type="checkbox" checked={lerobot} onChange={(e) => setLerobot(e.target.checked)} /> Include LeRobot-style annotation tables</label>
        <label className="check"><input type="checkbox" checked={media} onChange={(e) => setMedia(e.target.checked)} /> Include media files</label>
        {!final && <label className="check"><input type="checkbox" checked={provisional} onChange={(e) => setProvisional(e.target.checked)} /> Allow a provisional export (batch is not accepted; the archive is clearly marked)</label>}
        <button className="btn primary" disabled={req.busy || (!final && !provisional)} onClick={() => setConfirm(true)}>Request export</button>
      </div>
      {!final && <p className="note note-info">Only accepted batches produce a final export. This batch is <StateChip state={batch.status} />.</p>}
      <ErrorNote error={req.error} />
      {jobs.loading && !jobs.data && <Loading />}
      {jobs.error && !jobs.data && <ErrorState error={jobs.error} onRetry={jobs.reload} what="exports" />}
      {jobs.data && jobs.data.length === 0 && <Empty title="No exports yet">Request one above. Exports include the approved annotations, lineage and the audit trail.</Empty>}
      {jobs.data && jobs.data.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Requested</th><th>Status</th><th>Contents</th><th>File</th><th /></tr></thead>
            <tbody>
              {jobs.data.map((j) => (
                <tr key={j.id}>
                  <td className="nowrap">{fmtDate(j.created_at)}</td>
                  <td>
                    <StateChip state={j.status} />{j.status !== 'done' && j.status !== 'failed' && <span className="spinner small" aria-label="in progress" />}
                    {!!j.options?.provisional && <Chip tone="amber">provisional</Chip>}
                    {j.error && <div className="err small">{j.error}</div>}
                  </td>
                  <td className="small">{j.summary ? `${j.summary.episodes ?? '?'} episodes · ${j.summary.items ?? '?'} items` : '–'}{!!j.options?.include_media && ' · media'}{!!j.options?.lerobot && ' · lerobot'}</td>
                  <td className="small">{j.artifacts.map((a) => <div key={a.id}>{a.filename} <span className="muted">{fmtBytes(a.size_bytes)} · sha256 {short(a.sha256, 12)}…</span></div>)}</td>
                  <td className="right">{j.status === 'done' && j.artifacts[0] && <a className="btn small primary" href={j.artifacts[0].download_url} download>Download</a>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {confirm && (
        <Confirm title="Request an export?" confirmLabel="Request export" busy={req.busy} error={req.error} onConfirm={() => req.run()} onClose={() => setConfirm(false)}>
          <p>{final ? 'A final export of the accepted annotations is generated in the background. The first final export marks the batch and its episodes as exported.' : 'A provisional export of work in progress is generated and marked as provisional.'}</p>
        </Confirm>
      )}
    </section>
  );
}

// ------------------------------------------------------------------ sharing
function SharingTab({ batch, onChanged }: { batch: Batch; onChanged: () => void }) {
  const [pending, setPending] = useState<{ key: 'shared_with_customers' | 'customer_exports_allowed'; value: boolean } | null>(null);
  const save = useAction(async () => {
    if (!pending) return;
    await patch(`/api/batches/${batch.id}`, { [pending.key]: pending.value });
    setPending(null);
    onChanged();
  });
  const Row = ({ k, title, desc, disabled }: { k: 'shared_with_customers' | 'customer_exports_allowed'; title: string; desc: string; disabled?: boolean }) => (
    <div className="toggle-row">
      <div>
        <strong>{title}</strong>
        <p className="muted small">{desc}</p>
      </div>
      <button type="button" role="switch" aria-checked={batch[k]} className={`switch-btn${batch[k] ? ' on' : ''}`} disabled={disabled || save.busy} onClick={() => setPending({ key: k, value: !batch[k] })}>
        <span className="sr-only">{title}</span><span aria-hidden>{batch[k] ? 'On' : 'Off'}</span>
      </button>
    </div>
  );
  return (
    <section className="panel narrow">
      <h2>Customer sharing</h2>
      <p className="muted">Customers never see work in progress, per-person breakdowns or internal reviews — only what is switched on here.</p>
      <Row k="shared_with_customers" title="Share this batch with customers" desc="Project members with the customer role can see the decided quality report and the accepted episodes (video and approved annotation, read-only)." />
      <Row k="customer_exports_allowed" title="Allow customers to download exports" desc="Customers can download final exports once the batch is accepted. Requires sharing to be on." disabled={!batch.shared_with_customers && !batch.customer_exports_allowed} />
      {pending && (
        <Confirm
          title={`${pending.value ? 'Turn on' : 'Turn off'}: ${pending.key === 'shared_with_customers' ? 'share with customers' : 'customer export downloads'}?`}
          confirmLabel={pending.value ? 'Turn on' : 'Turn off'}
          danger={pending.value}
          busy={save.busy}
          error={save.error}
          onConfirm={() => save.run()}
          onClose={() => setPending(null)}
        >
          <p>{pending.value ? 'Customer accounts on this project get access immediately.' : 'Customer accounts lose this access immediately.'} The change is recorded in the audit trail.</p>
        </Confirm>
      )}
    </section>
  );
}

// ------------------------------------------------------------------ audit
function AuditTab({ batch }: { batch: Batch }) {
  const [action, setAction] = useState('');
  const [applied, setApplied] = useState('');
  const [limit, setLimit] = useState(100);
  const url = useMemo(() => `/api/projects/${batch.project_id}/audit?batch_id=${batch.id}&limit=${limit}${applied ? `&action=${encodeURIComponent(applied)}` : ''}`, [batch, limit, applied]);
  const audit = useApi<AuditEvent[]>(url);
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Audit trail</h2>
        <form className="page-actions" onSubmit={(e) => { e.preventDefault(); setApplied(action.trim()); }}>
          <label className="inline-field"><span className="sr-only">Action prefix</span><input placeholder="action prefix, e.g. batch." value={action} onChange={(e) => setAction(e.target.value)} /></label>
          <button className="btn" type="submit">Filter</button>
          <button className="btn" type="button" onClick={() => audit.reload()}>Refresh</button>
        </form>
      </div>
      {audit.loading && !audit.data && <Loading />}
      {audit.error && !audit.data && <ErrorState error={audit.error} onRetry={audit.reload} what="the audit trail" needRole="admin" />}
      {audit.data && <AuditTable rows={audit.data} />}
      {audit.data && audit.data.length >= limit && limit < 500 && <p><button className="btn" onClick={() => setLimit(500)}>Show up to 500</button></p>}
    </section>
  );
}
