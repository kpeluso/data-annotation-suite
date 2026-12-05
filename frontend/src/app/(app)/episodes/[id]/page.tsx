'use client';
import { useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { useApi } from '@/lib/useApi';
import type { AgentWork, AnnotationView, Review, Revision } from '@/lib/types';
import { RunStatus } from '@/components/AgentsTab';
import AnnotationEditor from '@/components/AnnotationEditor';
import { ReviewCard, useEpisodeMedia } from '@/components/Workspace';
import { Chip, Empty, ErrorState, Loading, PageHeader, StateChip, Tabs } from '@/components/ui';
import { fmtBytes, fmtDate, fmtDur, short } from '@/lib/format';

export default function EpisodePage() {
  const { id } = useParams<{ id: string }>();
  const { ep, telemetry, ctrl, streams } = useEpisodeMedia(id);
  const anno = useApi<AnnotationView>(`/api/episodes/${id}/annotation`);
  const caps = new Set(ep.data?.capabilities || []);
  const internal = caps.has('admin') || caps.has('adjudicate');
  const canRevs = caps.has('admin') || caps.has('adjudicate') || caps.has('annotate');
  const revisions = useApi<Revision[]>(ep.data && canRevs ? `/api/episodes/${id}/revisions` : null);
  const reviews = useApi<Review[]>(ep.data && internal ? `/api/episodes/${id}/reviews` : null);
  const aiWork = useApi<AgentWork>(ep.data && internal ? `/api/episodes/${id}/agent-work` : null);
  const [tab, setTab] = useState('annotation');
  const [revId, setRevId] = useState<string | null>(null);

  if (ep.loading && !ep.data) return <Loading label="Loading episode…" />;
  if (ep.error && !ep.data) return <ErrorState error={ep.error} onRetry={ep.reload} what="the episode" />;
  if (!ep.data) return null;
  const e = ep.data;
  const customerOnly = caps.size === 1 && caps.has('customer');
  const a = anno.data;
  const chosen = (revId && revisions.data?.find((r) => r.id === revId)) || a?.approved || a?.latest_submitted || a?.draft || null;
  const which = !chosen ? '' : chosen.id === a?.approved?.id ? 'approved' : chosen.id === a?.latest_submitted?.id ? 'latest submitted' : chosen.status === 'draft' ? 'draft' : `revision ${chosen.revision_no}`;

  const actions = (
    <>
      {caps.has('annotate') && ['assigned', 'annotating', 'rework'].includes(e.state) && <Link className="btn primary" href={`/episodes/${id}/annotate`}>{e.state === 'rework' ? 'Rework' : 'Annotate'}</Link>}
      {caps.has('review') && e.state === 'independent_review' && <Link className="btn primary" href={`/episodes/${id}/review`}>Review</Link>}
      {(caps.has('adjudicate') || caps.has('admin')) && e.state === 'adjudication' && <Link className="btn primary" href={`/episodes/${id}/adjudicate`}>{caps.has('adjudicate') ? 'Adjudicate' : 'View dispute'}</Link>}
      {internal && e.state !== 'adjudication' && e.rework_count >= 0 && <Link className="btn" href={`/episodes/${id}/adjudicate`}>Adjudication history</Link>}
    </>
  );

  return (
    <div className="page">
      <PageHeader
        crumbs={customerOnly ? <><Link href="/reports">Reports</Link> / <Link href={`/reports/batches/${e.batch.id}`}>{e.batch.name}</Link></> : <><Link href={`/projects/${e.project_id}`}>Project</Link> / {caps.has('admin') ? <Link href={`/batches/${e.batch.id}`}>{e.batch.name}</Link> : e.batch.name}</>}
        title={e.name}
        sub={
          <>
            <StateChip state={e.state} /> {e.rework_count > 0 && <Chip tone="orange">rework ×{e.rework_count}</Chip>} <span className="muted">{fmtDur(e.duration_s)} · {streams.length} camera(s) · {e.sensor_streams.length} sensor stream(s)</span>
          </>
        }
        actions={actions}
      />
      {e.task_instruction && <div className="task-instruction"><span className="field-label">Task</span> {e.task_instruction}</div>}
      {(e.ingest_errors || []).length > 0 && (
        <div className="note note-error" role="alert">
          <strong>Ingestion failed.</strong>
          <ul>{e.ingest_errors!.map((x, i) => <li key={i}>{x.message}</li>)}</ul>
          {caps.has('admin') && <p>Fix or re-upload the media from the <Link href={`/batches/${e.batch.id}`}>batch page</Link>, then retry ingestion.</p>}
        </div>
      )}
      <Tabs
        value={tab}
        onChange={setTab}
        tabs={[
          { key: 'annotation', label: customerOnly ? 'Approved annotation' : 'Video & annotation' },
          { key: 'media', label: 'Media & metadata' },
          ...(e.transitions ? [{ key: 'timeline', label: 'State timeline', badge: e.transitions.length }] : []),
          ...(canRevs ? [{ key: 'revisions', label: 'Revisions', badge: revisions.data?.length }] : []),
          ...(internal ? [{ key: 'reviews', label: 'Reviews', badge: reviews.data?.length }] : []),
          ...(aiWork.data?.steps.length ? [{ key: 'ai', label: 'AI work', badge: aiWork.data.steps.length }] : []),
        ]}
      />

      {tab === 'annotation' && (
        <section className="panel flush">
          {anno.loading && !a && <Loading />}
          {anno.error && !a && <ErrorState error={anno.error} onRetry={anno.reload} what="the annotation" />}
          {a?.blinded && <div className="note note-info">Blind review in progress: the annotation is hidden from you until you submit your independent pass. <Link href={`/episodes/${id}/review`}>Open the review</Link>.</div>}
          {a && !a.blinded && (
            <>
              {!!aiWork.data?.steps.length && (
                <p className="note note-info viewer-caption">AI agents worked on this episode ({[...new Set(aiWork.data.steps.map((x) => x.role))].join(', ')}). <button className="linkish" onClick={() => setTab('ai')}>See what each one did</button>.</p>
              )}
              <p className="muted small viewer-caption">
                {chosen ? <>Showing the <strong>{which}</strong> annotation (revision {chosen.revision_no}, {chosen.origin}{chosen.submitted_at ? `, submitted ${fmtDate(chosen.submitted_at)}` : ''}). Read-only.</> : 'No annotation has been saved for this episode yet; the player and telemetry are shown.'}
              </p>
              <div className="viewer">
                <AnnotationEditor
                  key={chosen?.id || 'none'}
                  ctrl={ctrl}
                  schema={a.schema}
                  streams={streams}
                  telemetry={telemetry}
                  initialPayload={chosen?.payload || { episode_labels: {}, items: [] }}
                  issues={chosen?.validation?.issues}
                  readOnly
                  initialTab="episode"
                />
              </div>
            </>
          )}
        </section>
      )}

      {tab === 'media' && (
        <>
          <section className="panel">
            <h2>Camera streams</h2>
            <div className="table-wrap">
              <table className="table">
                <thead><tr><th>Camera</th><th>Resolution</th><th className="right">FPS</th><th className="right">Duration</th><th className="right">Offset</th><th className="right">Frames</th><th>Codec</th><th>Transcode</th></tr></thead>
                <tbody>
                  {streams.map((s) => (
                    <tr key={s.id}>
                      <th scope="row">{s.camera}</th>
                      <td className="mono">{s.width}×{s.height}</td>
                      <td className="right mono">{s.fps ?? '–'}</td>
                      <td className="right mono">{fmtDur(s.duration_s)}</td>
                      <td className="right mono">{s.start_offset_s} s</td>
                      <td className="right mono">{s.frame_count ?? '–'}</td>
                      <td className="mono">{s.codec || '–'}</td>
                      <td><StateChip state={s.transcode_status} />{s.transcode_error && <div className="err small">{s.transcode_error}</div>}</td>
                    </tr>
                  ))}
                  {!streams.length && <tr><td colSpan={8} className="muted">No video streams.</td></tr>}
                </tbody>
              </table>
            </div>
          </section>
          <div className="grid2">
            <section className="panel">
              <h2>Sensor streams</h2>
              {e.sensor_streams.length ? (
                <table className="table compact">
                  <thead><tr><th>Name</th><th>Kind</th><th>Shape</th><th className="right">Rate</th></tr></thead>
                  <tbody>{e.sensor_streams.map((s) => <tr key={s.id}><th scope="row">{s.name}</th><td>{s.kind}</td><td className="mono">{s.shape.join(' × ')}</td><td className="right mono">{s.rate_hz ? `${s.rate_hz} Hz` : '–'}</td></tr>)}</tbody>
                </table>
              ) : <p className="muted">No telemetry was uploaded.</p>}
            </section>
            <section className="panel">
              <h2>Metadata</h2>
              <table className="table compact kv">
                <tbody>
                  <tr><th scope="row">Episode id</th><td className="mono">{e.id}</td></tr>
                  <tr><th scope="row">Created</th><td>{fmtDate(e.created_at)}</td></tr>
                  <tr><th scope="row">Updated</th><td>{fmtDate(e.updated_at)}</td></tr>
                  {e.annotator !== undefined && <tr><th scope="row">Annotator</th><td>{e.annotator ? `${e.annotator.display_name} (${e.annotator.email})` : 'unassigned'}</td></tr>}
                  {e.reviewer !== undefined && <tr><th scope="row">Reviewer</th><td>{e.reviewer ? `${e.reviewer.display_name} (${e.reviewer.email})` : 'unassigned'}{e.review_status ? ` · ${e.review_status}` : ''}</td></tr>}
                  {e.correlation_id && <tr><th scope="row">Correlation id</th><td className="mono">{e.correlation_id}</td></tr>}
                </tbody>
              </table>
              <pre className="code">{JSON.stringify(e.meta, null, 2)}</pre>
            </section>
          </div>
          {e.assets && (
            <section className="panel">
              <h2>Original files</h2>
              <table className="table compact">
                <thead><tr><th>File</th><th>Kind</th><th className="right">Size</th><th>Status</th><th>SHA-256</th></tr></thead>
                <tbody>{e.assets.map((x) => <tr key={x.id}><th scope="row">{x.filename}</th><td>{x.kind}</td><td className="right mono">{fmtBytes(x.size_bytes)}</td><td><StateChip state={x.status === 'uploaded' ? 'done' : x.status} title={x.status} /></td><td className="mono small">{x.sha256 || '–'}</td></tr>)}</tbody>
              </table>
            </section>
          )}
        </>
      )}

      {tab === 'timeline' && e.transitions && (
        <section className="panel">
          <h2>State timeline</h2>
          <ol className="state-timeline">
            {e.transitions.map((t, i) => (
              <li key={i}>
                <span className="when mono">{fmtDate(t.at)}</span>
                <span className="what">{t.from ? <><StateChip state={t.from} /> → </> : null}<StateChip state={t.to} /></span>
                <span className="who">{t.actor ? <>{t.actor.display_name || t.actor.email}{t.actor.is_agent && <span className="chip tiny tone-teal">AI agent</span>}</> : <Chip tone="gray">{t.actor_type}</Chip>}</span>
                <span className="why">{t.reason}</span>
              </li>
            ))}
            {!e.transitions.length && <li className="muted">No transitions recorded.</li>}
          </ol>
        </section>
      )}

      {tab === 'revisions' && (
        <section className="panel">
          <h2>Revision history</h2>
          {revisions.loading && !revisions.data && <Loading />}
          {revisions.error && <ErrorState error={revisions.error} onRetry={revisions.reload} what="revisions" />}
          {revisions.data && revisions.data.length === 0 && <Empty title="No revisions yet">A revision is created when the annotator starts work; every submission is preserved.</Empty>}
          {revisions.data && revisions.data.length > 0 && (
            <div className="table-wrap">
              <table className="table">
                <thead><tr><th>#</th><th>Status</th><th>Origin</th><th>Parent</th><th className="right">Items</th><th>Submitted</th><th>Payload hash</th><th /></tr></thead>
                <tbody>
                  {revisions.data.map((r) => (
                    <tr key={r.id} className={chosen?.id === r.id ? 'sel' : ''}>
                      <td className="mono">{r.revision_no}</td>
                      <td><StateChip state={r.status} />{e.approved_revision_id === r.id && <Chip tone="green">approved</Chip>}</td>
                      <td>{r.origin}</td>
                      <td className="mono">{r.parent_revision_id ? `#${revisions.data!.find((x) => x.id === r.parent_revision_id)?.revision_no ?? short(r.parent_revision_id)}` : '–'}</td>
                      <td className="right mono">{r.payload?.items.length ?? '–'}</td>
                      <td>{fmtDate(r.submitted_at)}</td>
                      <td className="mono small">{r.payload_sha256 ? `${short(r.payload_sha256, 16)}…` : '–'}</td>
                      <td className="right"><button className="btn small" onClick={() => { setRevId(r.id); setTab('annotation'); }}>View</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === 'ai' && aiWork.data && (
        <section className="panel">
          <h2>What the AI agents did</h2>
          <p className="muted small">In order. The annotation they produced is on the “Video &amp; annotation” tab, their reviews with findings on “Reviews”, and a decided dispute under “Adjudication history”. Total model cost for this episode: <strong>${aiWork.data.total_cost_usd.toFixed(4)}</strong>.</p>
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>#</th><th>Step</th><th>Agent</th><th>Outcome</th><th>What it did</th><th className="right">Calls</th><th className="right">Tokens in / out</th><th className="right">Cost</th><th>Finished</th>{aiWork.data.can_open_log && <th />}</tr></thead>
              <tbody>
                {aiWork.data.steps.map((r, i) => {
                  const res = r.result || {};
                  const extra = typeof res.rationale === 'string' ? res.rationale : typeof res.summary === 'string' ? res.summary : typeof res.notes === 'string' ? res.notes : '';
                  return (
                    <tr key={r.id}>
                      <td className="mono">{i + 1}</td>
                      <td>{r.role}</td>
                      <td><strong>{r.agent.name}</strong><div className="mono small">{r.model}</div></td>
                      <td><RunStatus status={r.status} />{typeof res.confidence === 'number' && <div className="muted small">confidence {res.confidence.toFixed(2)}</div>}</td>
                      <td className="reason">
                        {r.error ? <><span className="mono small">{r.error_code}</span> {r.error}</> : r.summary}
                        {extra && <div className="quote">{extra}</div>}
                        {r.notes.filter((n) => n.kind !== 'frames.sampled' || n.level !== 'info').map((n, k) => <div key={k} className="muted small">{n.message}</div>)}
                        {r.notes.filter((n) => n.kind === 'frames.sampled' && n.level === 'info').slice(0, 1).map((n, k) => <div key={`f${k}`} className="muted small">{n.message}</div>)}
                      </td>
                      <td className="right mono">{r.model_calls}</td>
                      <td className="right mono nowrap">{r.input_tokens.toLocaleString()} / {r.output_tokens.toLocaleString()}</td>
                      <td className="right mono">${r.cost_usd.toFixed(4)}</td>
                      <td className="muted nowrap">{fmtDate(r.finished_at)}</td>
                      {aiWork.data!.can_open_log && <td><Link href={`/projects/${aiWork.data!.project_id}/admin?run=${r.id}#agents`}>Full log</Link></td>}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="muted small">The agents saw sampled still frames, not the full video. “Full log” (project admins) shows every prompt and model answer.</p>
        </section>
      )}

      {tab === 'reviews' && (
        <section className="panel">
          <h2>All reviews with provenance</h2>
          {reviews.loading && !reviews.data && <Loading />}
          {reviews.error && <ErrorState error={reviews.error} onRetry={reviews.reload} what="reviews" needRole="admin or adjudicator" />}
          {reviews.data && reviews.data.length === 0 && <Empty title="No reviews yet">Machine and human reviews appear here after the annotation is submitted.</Empty>}
          <div className="review-grid">
            {(reviews.data || []).map((r) => {
              const rev = revisions.data?.find((x) => x.id === r.revision_id);
              return (
                <div key={r.id}>
                  <div className="muted small">on revision {rev ? `#${rev.revision_no}` : short(r.revision_id)}</div>
                  <ReviewCard r={r} items={rev?.payload?.items} tracks={a?.schema.tracks} onSeek={(f) => { if (f.start_s != null) { ctrl.seek(f.start_s); setTab('annotation'); } }} />
                </div>
              );
            })}
          </div>
        </section>
      )}
    </div>
  );
}
