'use client';
import { useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { post } from '@/lib/api';
import { useAction } from '@/lib/useApi';
import type { Project } from '@/lib/types';
import { useSession } from '@/components/AppShell';
import { Empty, ErrorNote, Field, Modal, PageHeader } from '@/components/ui';

export default function ProjectsPage() {
  const { me, orgId, reloadMe } = useSession();
  const router = useRouter();
  const org = me.orgs.find((o) => o.id === orgId);
  const canCreate = org && (org.role === 'owner' || org.role === 'admin');
  const projects = me.projects.filter((p) => !orgId || p.org_id === orgId);
  const [open, setOpen] = useState(false);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const create = useAction(async () => {
    const p = await post<Project>(`/api/orgs/${orgId}/projects`, { name: name.trim(), description, settings: {} });
    await reloadMe();
    router.push(`/projects/${p.id}`);
  });

  return (
    <div className="page">
      <PageHeader title="Projects" sub={org ? org.name : undefined} actions={canCreate && <button className="btn primary" onClick={() => setOpen(true)}>New project</button>} />
      {projects.length === 0 ? (
        <Empty title="No projects yet">{canCreate ? 'Create a project to define a task schema, a QA policy and your first batch.' : 'You have not been added to a project. Ask an organization admin for access.'}</Empty>
      ) : (
        <div className="cards">
          {projects.map((p) => (
            <Link key={p.id} href={p.roles.every((r) => r === 'customer') ? '/reports' : `/projects/${p.id}`} className="card link-card">
              <h3>{p.name}</h3>
              <p className="chip-row">{p.roles.map((r) => <span key={r} className="chip tone-slate">{r}</span>)}</p>
            </Link>
          ))}
        </div>
      )}
      {open && (
        <Modal
          title="New project"
          onClose={() => setOpen(false)}
          footer={
            <>
              <button className="btn" onClick={() => setOpen(false)} disabled={create.busy}>Cancel</button>
              <button className="btn primary" onClick={() => create.run()} disabled={create.busy || !name.trim()}>{create.busy ? 'Creating…' : 'Create project'}</button>
            </>
          }
        >
          <Field label="Name" required><input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} autoFocus /></Field>
          <Field label="Description"><textarea rows={3} value={description} onChange={(e) => setDescription(e.target.value)} /></Field>
          <p className="muted small">The project starts with an example task schema and an example QA policy (defaults to tune before real use).</p>
          <ErrorNote error={create.error} />
        </Modal>
      )}
    </div>
  );
}
