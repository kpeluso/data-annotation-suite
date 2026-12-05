'use client';
import Link from 'next/link';
import type { AuditEvent } from '@/lib/types';
import { fmtDate, short } from '@/lib/format';

export default function AuditTable({ rows }: { rows: AuditEvent[] }) {
  if (!rows.length) return <p className="muted">No audit events.</p>;
  return (
    <div className="table-wrap">
      <table className="table compact">
        <thead><tr><th>#</th><th>When</th><th>Actor</th><th>Action</th><th>Entity</th><th>Rationale / data</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.seq}>
              <td className="mono muted">{r.seq}</td>
              <td className="nowrap">{fmtDate(r.at)}</td>
              <td>{r.actor ? <>{r.actor.display_name || r.actor.email}{r.actor.is_agent && <span className="chip tiny tone-teal">AI agent</span>}</> : <span className="chip tone-gray">{r.actor_type}</span>}</td>
              <td className="mono">{r.action}</td>
              <td className="mono small">
                {r.episode_id ? <Link href={`/episodes/${r.episode_id}`}>episode {short(r.episode_id)}</Link> : `${r.entity_type} ${short(r.entity_id)}`}
              </td>
              <td>
                {r.rationale && <div>{r.rationale}</div>}
                {r.data && Object.keys(r.data).length > 0 && (
                  <details className="small">
                    <summary className="muted">data</summary>
                    <pre className="code">{JSON.stringify(r.data, null, 2)}</pre>
                  </details>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
