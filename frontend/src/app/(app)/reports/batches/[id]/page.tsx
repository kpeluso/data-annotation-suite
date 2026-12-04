'use client';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { useApi } from '@/lib/useApi';
import type { Dashboard, EpisodeRow, ExportJob } from '@/lib/types';
import { useCurrentProject } from '@/components/AppShell';
import { ResultSummary } from '@/components/QADashboard';
import { Empty, ErrorState, Loading, PageHeader, StateChip } from '@/components/ui';
import { fmtBytes, fmtDate, fmtDur, short } from '@/lib/format';

/** Read-only batch report. Customers get the decided result only; admins previewing it see the same view. */
export default function BatchReportPage() {
  const { id } = useParams<{ id: string }>();
  const dash = useApi<Dashboard>(`/api/batches/${id}/dashboard`);
  useCurrentProject(dash.data?.batch.project_id);
  const eps = useApi<EpisodeRow[]>(dash.data ? `/api/batches/${id}/episodes` : null);
  const isAdmin = !!dash.data?.roles.includes('admin');
  const exportsAllowed = isAdmin || !!dash.data?.exports_allowed;
  const jobs = useApi<ExportJob[]>(dash.data && exportsAllowed ? `/api/batches/${id}/exports` : null);

  if (dash.loading && !dash.data) return <Loading />;
  if (dash.error && !dash.data) return <ErrorState error={dash.error} onRetry={dash.reload} what="the report" needRole="customer (with the batch shared) or admin" />;
  if (!dash.data) return null;
  const d = dash.data;
  const result = d.result ?? d.history?.find((r) => r.status === 'decided') ?? null;
  const visible = (eps.data || []).filter((e) => e.state === 'accepted' || e.state === 'exported');
  const finals = (jobs.data || []).filter((j) => j.status === 'done' && !j.options?.provisional);

  return (
    <div className="page">
      <PageHeader
        crumbs={<Link href="/reports">Reports</Link>}
        title={d.batch.name}
        sub={<>Batch <StateChip state={d.batch.status} /></>}
        actions={isAdmin && <Link className="btn" href={`/batches/${id}#qa`}>Internal QA dashboard</Link>}
      />
      {isAdmin && <p className="note note-info">Admin preview of the customer report. Customers see exactly this: the decided result without per-person breakdowns{d.batch.shared_with_customers ? '' : ' — but this batch is not shared with customers yet'}.</p>}
      <section className="panel">
        <h2>Quality result</h2>
        {result ? <ResultSummary r={isAdmin ? { ...result, decided_by: null } : result} internal={false} /> : <Empty title="No decided quality result yet">The quality gate for this batch has not been decided.</Empty>}
      </section>
      <section className="panel">
        <h2>Accepted episodes <span className="count">{visible.length}</span></h2>
        {eps.loading && !eps.data && <Loading />}
        {eps.error && !eps.data && <ErrorState error={eps.error} onRetry={eps.reload} what="episodes" />}
        {eps.data && visible.length === 0 && <p className="muted">No accepted episodes yet.</p>}
        {visible.length > 0 && (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Episode</th><th>State</th><th className="right">Length</th><th>Task</th><th /></tr></thead>
              <tbody>
                {visible.map((e) => (
                  <tr key={e.id}>
                    <td><Link href={`/episodes/${e.id}`}><strong>{e.name}</strong></Link></td>
                    <td><StateChip state={e.state} /></td>
                    <td className="right mono">{fmtDur(e.duration_s)}</td>
                    <td className="muted">{e.task_instruction}</td>
                    <td className="right"><Link className="btn small" href={`/episodes/${e.id}`}>View video &amp; annotation</Link></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section className="panel" id="exports">
        <h2>Exports</h2>
        {!exportsAllowed && <p className="muted">Export downloads have not been enabled for this batch. Ask your project contact if you need the data files.</p>}
        {exportsAllowed && jobs.loading && !jobs.data && <Loading />}
        {exportsAllowed && jobs.error && !jobs.data && <ErrorState error={jobs.error} onRetry={jobs.reload} what="exports" />}
        {exportsAllowed && jobs.data && finals.length === 0 && <p className="muted">No final export has been generated yet.</p>}
        {finals.length > 0 && (
          <table className="table">
            <thead><tr><th>Generated</th><th>File</th><th>Contents</th><th /></tr></thead>
            <tbody>
              {finals.map((j) => (
                <tr key={j.id}>
                  <td>{fmtDate(j.finished_at || j.created_at)}</td>
                  <td className="small">{j.artifacts.map((a) => <div key={a.id}>{a.filename} <span className="muted">{fmtBytes(a.size_bytes)} · sha256 {short(a.sha256, 12)}…</span></div>)}</td>
                  <td className="small">{j.summary ? `${j.summary.episodes ?? '?'} episodes · ${j.summary.items ?? '?'} items` : '–'}</td>
                  <td className="right">{j.artifacts[0] && <a className="btn small primary" href={j.artifacts[0].download_url} download>Download</a>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  );
}
