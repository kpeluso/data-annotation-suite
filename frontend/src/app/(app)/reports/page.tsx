'use client';
import Link from 'next/link';
import { useApi } from '@/lib/useApi';
import type { ReportCard } from '@/lib/types';
import { Empty, ErrorState, Loading, PageHeader, Stat, StateChip } from '@/components/ui';
import { fmtDate, fmtMetric, humanize } from '@/lib/format';

export default function ReportsPage() {
  const reports = useApi<ReportCard[]>('/api/reports/batches');
  return (
    <div className="page">
      <PageHeader title="Reports" sub="Batches that have been explicitly shared with customers, with their decided quality result." />
      {reports.loading && !reports.data && <Loading />}
      {reports.error && !reports.data && <ErrorState error={reports.error} onRetry={reports.reload} what="reports" />}
      {reports.data && reports.data.length === 0 && <Empty title="Nothing has been shared yet">Batches appear here once a project admin shares them. Work in progress is never shown.</Empty>}
      <div className="cards wide">
        {(reports.data || []).map((r) => (
          <article key={r.batch.id} className="card">
            <header className="card-head">
              <div>
                <div className="muted small">{r.project.name}</div>
                <h3><Link href={`/reports/batches/${r.batch.id}`}>{r.batch.name}</Link></h3>
              </div>
              <div className="right">
                {r.outcome ? <StateChip state={r.outcome} /> : <span className="chip tone-gray">not decided</span>}
                <div className="muted small">{r.decided_at ? `decided ${fmtDate(r.decided_at)}` : <>batch <StateChip state={r.batch.status} /></>}</div>
              </div>
            </header>
            {r.summary ? (
              <div className="stats small">
                {(['episodes_total', 'episodes_approved', 'episode_pass_rate', 'schema_completeness', 'residual_critical_defect_rate', 'residual_major_defect_rate', 'indeterminate_rate'] as const).map((k) => (
                  <Stat key={k} label={humanize(k)} value={fmtMetric(k, r.summary![k])} />
                ))}
              </div>
            ) : <p className="muted">The quality gate has not been decided for this batch.</p>}
            <footer className="card-foot">
              <span className="muted small">{r.accepted_episodes} accepted episode(s)</span>
              <span className="grow" />
              <Link className="btn" href={`/reports/batches/${r.batch.id}`}>Open report</Link>
              {r.exports_allowed && <Link className="btn primary" href={`/reports/batches/${r.batch.id}#exports`}>Exports</Link>}
            </footer>
          </article>
        ))}
      </div>
    </div>
  );
}
