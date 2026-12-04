'use client';
import Link from 'next/link';
import { useApi } from '@/lib/useApi';
import type { Queue, QueueRow } from '@/lib/types';
import { useSession } from '@/components/AppShell';
import { Chip, Empty, ErrorState, Loading, PageHeader, StateChip } from '@/components/ui';
import { fmtAgo, fmtDur } from '@/lib/format';

const QUEUES: { key: keyof Queue; title: string; path: string; action: string; role: string; empty: string }[] = [
  { key: 'annotate', title: 'Annotate', path: 'annotate', action: 'Open', role: 'annotator', empty: 'No episodes are assigned to you for annotation.' },
  { key: 'review', title: 'Review', path: 'review', action: 'Review', role: 'reviewer', empty: 'No submitted annotations are waiting for your review.' },
  { key: 'adjudicate', title: 'Adjudicate', path: 'adjudicate', action: 'Adjudicate', role: 'adjudicator', empty: 'No disputes are waiting for adjudication.' },
];

function QueueTable({ rows, path, action }: { rows: QueueRow[]; path: string; action: string }) {
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr><th>Episode</th><th>State</th><th>Batch</th><th>Project</th><th className="right">Length</th><th>Updated</th><th /></tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}>
              <td><Link href={`/episodes/${r.id}/${path}`}><strong>{r.name}</strong></Link></td>
              <td><StateChip state={r.state} /> {r.rework_count > 0 && <Chip tone="orange" title="Times returned for rework">round {r.rework_count}</Chip>}</td>
              <td>{r.batch.name}</td>
              <td className="muted">{r.project.name}</td>
              <td className="right mono">{fmtDur(r.duration_s)}</td>
              <td className="muted">{fmtAgo(r.updated_at)}</td>
              <td className="right"><Link className="btn small primary" href={`/episodes/${r.id}/${path}`}>{action}</Link></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function MyWorkPage() {
  const { me } = useSession();
  const q = useApi<Queue>('/api/me/queue', { pollMs: 15000 });
  const roles = new Set(me.projects.flatMap((p) => p.roles));
  const workRoles = ['annotator', 'reviewer', 'adjudicator'].filter((r) => roles.has(r as never));
  const customerOnly = roles.size > 0 && [...roles].every((r) => r === 'customer');

  return (
    <div className="page">
      <PageHeader title="My work" sub="Everything waiting for you, across projects." actions={<button className="btn" onClick={() => q.reload()} disabled={q.loading}>Refresh</button>} />
      {q.loading && !q.data && <Loading />}
      {q.error && !q.data && <ErrorState error={q.error} onRetry={q.reload} what="your queue" />}
      {q.data && customerOnly && (
        <Empty title="No work queues for customer accounts" action={<Link className="btn primary" href="/reports">Open reports</Link>}>
          Your account has read-only access to shared results.
        </Empty>
      )}
      {q.data && !customerOnly && QUEUES.map((d) => {
        const rows = q.data![d.key];
        const hasRole = roles.has(d.role as never);
        if (!hasRole && !rows.length) return null;
        return (
          <section className="panel" key={d.key} aria-labelledby={`q-${d.key}`}>
            <h2 id={`q-${d.key}`}>{d.title} <span className="count">{rows.length}</span></h2>
            {rows.length ? <QueueTable rows={rows} path={d.path} action={d.action} /> : <Empty title="Queue empty">{d.empty}</Empty>}
          </section>
        );
      })}
      {q.data && !customerOnly && workRoles.length === 0 && (
        <Empty title="You have no annotator, reviewer or adjudicator role" action={<Link className="btn" href="/projects">Go to projects</Link>}>
          Work queues appear here once a project admin gives you one of those roles. Admins manage batches from Projects.
        </Empty>
      )}
    </div>
  );
}
