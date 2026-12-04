'use client';
import { useState } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { post } from '@/lib/api';
import { useAction, useApi } from '@/lib/useApi';
import type { Batch, Policy, Project, TaskDef } from '@/lib/types';
import { BoolChip, Empty, ErrorNote, ErrorState, Field, Loading, Modal, PageHeader, StateBar, StateChip, StateCounts } from '@/components/ui';
import { fmtDate } from '@/lib/format';

export default function ProjectPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const project = useApi<Project>(`/api/projects/${id}`);
  const batches = useApi<Batch[]>(`/api/projects/${id}/batches`, { pollMs: 10000 });
  const isAdmin = !!project.data?.roles.includes('admin');
  const [open, setOpen] = useState(false);

  if (project.loading && !project.data) return <Loading />;
  if (project.error && !project.data) return <ErrorState error={project.error} onRetry={project.reload} what="the project" />;
  if (!project.data) return null;
  const p = project.data;
  const license = typeof p.settings?.data_license === 'string' ? p.settings.data_license : null;

  return (
    <div className="page">
      <PageHeader
        crumbs={<Link href="/projects">Projects</Link>}
        title={p.name}
        sub={
          <>
            {p.description && <span>{p.description} · </span>}
            <span className="chip-row inline">{p.roles.map((r) => <span key={r} className="chip tone-slate">{r}</span>)}</span>
            {license && <span className="muted"> · data license: {license}</span>}
          </>
        }
        actions={isAdmin && (
          <>
            <Link className="btn" href={`/projects/${id}/admin`}>Project admin</Link>
            <button className="btn primary" onClick={() => setOpen(true)}>New batch</button>
          </>
        )}
      />
      <section className="panel">
        <h2>Batches <span className="count">{batches.data?.length ?? ''}</span></h2>
        {batches.loading && !batches.data && <Loading />}
        {batches.error && !batches.data && <ErrorState error={batches.error} onRetry={batches.reload} what="batches" />}
        {batches.data && batches.data.length === 0 && (
          <Empty title="No batches" action={isAdmin ? <button className="btn primary" onClick={() => setOpen(true)}>Create the first batch</button> : undefined}>
            {isAdmin ? 'A batch groups episodes that are annotated with one task schema and accepted together through the quality gate.' : 'Nothing has been created or shared in this project yet.'}
          </Empty>
        )}
        {batches.data && batches.data.length > 0 && (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Batch</th><th>Status</th><th style={{ width: '32%' }}>Episodes by state</th><th>Shared</th><th>Created</th></tr></thead>
              <tbody>
                {batches.data.map((b) => {
                  const total = Object.values(b.episode_counts || {}).reduce((a, n) => a + n, 0);
                  const href = isAdmin ? `/batches/${b.id}` : p.roles.includes('customer') ? `/reports/batches/${b.id}` : null;
                  return (
                    <tr key={b.id}>
                      <td>{href ? <Link href={href}><strong>{b.name}</strong></Link> : <strong>{b.name}</strong>}</td>
                      <td><StateChip state={b.status} /></td>
                      <td>
                        {b.episode_counts ? (
                          <>
                            <StateBar counts={b.episode_counts} />
                            <div className="under"><span className="muted">{total} total</span> <StateCounts counts={b.episode_counts} /></div>
                          </>
                        ) : <span className="muted">–</span>}
                      </td>
                      <td><BoolChip ok={b.shared_with_customers} yes="customers" no="internal" /></td>
                      <td className="muted">{fmtDate(b.created_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {!isAdmin && batches.data && batches.data.length > 0 && <p className="muted small">Your assigned episodes are listed under <Link href="/">My work</Link>. Batch management requires the admin role.</p>}
      </section>
      {open && <NewBatch projectId={id} onClose={() => setOpen(false)} onCreated={(b) => router.push(`/batches/${b.id}`)} />}
    </div>
  );
}

function NewBatch({ projectId, onClose, onCreated }: { projectId: string; onClose: () => void; onCreated: (b: Batch) => void }) {
  const tasks = useApi<TaskDef[]>(`/api/projects/${projectId}/tasks`);
  const policies = useApi<Policy[]>(`/api/projects/${projectId}/policies`);
  const [name, setName] = useState('');
  const [task, setTask] = useState('');
  const [policy, setPolicy] = useState('');
  const taskId = task || tasks.data?.[0]?.id || '';
  const policyId = policy || policies.data?.[0]?.id || '';
  const create = useAction(async () => {
    const b = await post<Batch>(`/api/projects/${projectId}/batches`, { name: name.trim(), task_definition_id: taskId, qa_policy_id: policyId === 'none' ? null : policyId || null });
    onCreated(b);
  });
  const t = tasks.data?.find((x) => x.id === taskId);
  return (
    <Modal
      title="New batch"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={create.busy}>Cancel</button>
          <button className="btn primary" onClick={() => create.run()} disabled={create.busy || !name.trim() || !taskId}>{create.busy ? 'Creating…' : 'Create batch'}</button>
        </>
      }
    >
      {(tasks.loading || policies.loading) && <Loading />}
      {tasks.error && <ErrorNote error={tasks.error} />}
      {policies.error && <ErrorNote error={policies.error} />}
      <Field label="Name" required><input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} autoFocus /></Field>
      <Field label="Task schema" required hint={t ? `Uses the current schema version (v${t.schemas[0]?.version}). The batch keeps this version even if the schema is edited later.` : undefined}>
        <select value={taskId} onChange={(e) => setTask(e.target.value)}>
          {(tasks.data || []).map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
        </select>
      </Field>
      <Field label="QA policy" hint="Routing rules and batch acceptance thresholds.">
        <select value={policyId} onChange={(e) => setPolicy(e.target.value)}>
          {(policies.data || []).map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
          <option value="none">Built-in example defaults</option>
        </select>
      </Field>
      <ErrorNote error={create.error} />
    </Modal>
  );
}
