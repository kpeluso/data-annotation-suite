'use client';
import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { del, patch, post, put } from '@/lib/api';
import { useAction, useApi } from '@/lib/useApi';
import type { Integrations, Invitation, Member, Policy, PolicyDef, Project, ProjectRole, TaskDef, TaskSchema, Threshold } from '@/lib/types';
import { useSession } from '@/components/AppShell';
import { BoolChip, Chip, Confirm, Empty, ErrorNote, ErrorState, Field, Loading, PageHeader, StateChip, Tabs } from '@/components/ui';
import { fmtDate, humanize } from '@/lib/format';
import { EDITOR_TYPES } from '@/lib/anno';
import AgentsTab from '@/components/AgentsTab';

const ROLES: ProjectRole[] = ['admin', 'annotator', 'reviewer', 'adjudicator', 'customer'];
const TABS = ['members', 'agents', 'schemas', 'policies', 'settings', 'integrations'];

export default function ProjectAdminPage() {
  const { id } = useParams<{ id: string }>();
  const project = useApi<Project>(`/api/projects/${id}`);
  const [tab, setTab] = useState('members');
  useEffect(() => {
    const h = window.location.hash.slice(1);
    if (TABS.includes(h)) setTab(h);
  }, []);

  if (project.loading && !project.data) return <Loading />;
  if (project.error && !project.data) return <ErrorState error={project.error} onRetry={project.reload} what="the project" />;
  if (!project.data) return null;
  const p = project.data;
  if (!p.roles.includes('admin')) {
    return (
      <div className="page">
        <PageHeader title="Project admin" crumbs={<Link href={`/projects/${id}`}>{p.name}</Link>} />
        <div className="state-box error" role="alert"><strong>Permission denied</strong><p>Project administration requires the admin role on “{p.name}”. Your roles: {p.roles.join(', ') || 'none'}.</p></div>
      </div>
    );
  }
  return (
    <div className="page">
      <PageHeader title="Project admin" crumbs={<><Link href="/projects">Projects</Link> / <Link href={`/projects/${id}`}>{p.name}</Link></>} />
      <Tabs
        value={tab}
        onChange={(k) => { setTab(k); window.history.replaceState(null, '', `#${k}`); }}
        tabs={[{ key: 'members', label: 'Members & roles' }, { key: 'agents', label: 'AI agents' }, { key: 'schemas', label: 'Task schemas' }, { key: 'policies', label: 'QA policies' }, { key: 'settings', label: 'Project settings' }, { key: 'integrations', label: 'Integrations' }]}
      />
      {tab === 'members' && <MembersTab project={p} />}
      {tab === 'agents' && <AgentsTab project={p} onProjectChanged={project.reload} />}
      {tab === 'schemas' && <SchemasTab project={p} />}
      {tab === 'policies' && <PoliciesTab project={p} />}
      {tab === 'settings' && <SettingsTab project={p} onSaved={project.reload} />}
      {tab === 'integrations' && <IntegrationsTab project={p} />}
    </div>
  );
}

// ------------------------------------------------------------------ members
function MembersTab({ project }: { project: Project }) {
  const { me } = useSession();
  const orgRole = me.orgs.find((o) => o.id === project.org_id)?.role;
  const orgAdmin = orgRole === 'owner' || orgRole === 'admin';
  const members = useApi<Member[]>(`/api/projects/${project.id}/members`);
  const invites = useApi<Invitation[]>(orgAdmin ? `/api/orgs/${project.org_id}/invitations` : null);
  const [savingId, setSavingId] = useState<string | null>(null);
  const setRoles = useAction(async (m: Member, roles: ProjectRole[]) => {
    setSavingId(m.id);
    await put(`/api/projects/${project.id}/members/${m.id}`, { roles });
    await members.reload();
  });
  const [email, setEmail] = useState('');
  const [invRoles, setInvRoles] = useState<Set<ProjectRole>>(new Set(['annotator']));
  const [invOrgRole, setInvOrgRole] = useState('member');
  const [invited, setInvited] = useState<{ email: string; email_delivered: boolean; note: string | null; email_mode: string } | null>(null);
  const invite = useAction(async () => {
    const r = await post<{ email: string; email_delivered: boolean; note: string | null; email_mode: string }>(`/api/orgs/${project.org_id}/invitations`, {
      email: email.trim(), org_role: invOrgRole, project_id: project.id, project_roles: [...invRoles],
    });
    setInvited(r);
    setEmail('');
    await invites.reload();
  });
  const [revoking, setRevoking] = useState<Invitation | null>(null);
  const revoke = useAction(async () => {
    if (!revoking) return;
    await del(`/api/orgs/${project.org_id}/invitations/${revoking.id}`);
    setRevoking(null);
    await invites.reload();
  });
  const pendingInv = (invites.data || []).filter((i) => i.status === 'pending' && (!i.project_id || i.project_id === project.id));

  return (
    <>
      <section className="panel">
        <h2>Members &amp; project roles</h2>
        <p className="muted small">Everyone in the organization is listed; tick the roles they hold on this project. Organization owners and admins are project admins implicitly. Changes apply immediately and are audited. AI agents are managed on the “AI agents” tab.</p>
        {members.loading && !members.data && <Loading />}
        {members.error && !members.data && <ErrorState error={members.error} onRetry={members.reload} what="members" needRole="admin" />}
        <ErrorNote error={setRoles.error} />
        {members.data && (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Person</th><th>Org role</th>{ROLES.map((r) => <th key={r} className="center">{r}</th>)}<th>Status</th></tr></thead>
              <tbody>
                {members.data.filter((m) => !m.is_agent).map((m) => {
                  const implicit = m.org_role === 'owner' || m.org_role === 'admin';
                  return (
                    <tr key={m.id}>
                      <td><strong>{m.display_name || m.email}</strong><div className="muted small">{m.email}</div></td>
                      <td><Chip tone={implicit ? 'indigo' : 'gray'}>{m.org_role}</Chip>{m.is_god && <span title="Can switch to any role and be assigned any work"><Chip tone="amber">god</Chip></span>}</td>
                      {ROLES.map((r) => {
                        const has = m.roles.includes(r);
                        const forced = r === 'admin' && implicit;
                        return (
                          <td key={r} className="center">
                            <input
                              type="checkbox"
                              aria-label={`${r} role for ${m.email}`}
                              checked={has || forced}
                              disabled={forced || setRoles.busy}
                              title={forced ? 'Implicit through the organization role' : undefined}
                              onChange={() => setRoles.run(m, has ? m.roles.filter((x) => x !== r) : [...m.roles, r])}
                            />
                          </td>
                        );
                      })}
                      <td>{setRoles.busy && savingId === m.id ? <span className="muted small">saving…</span> : <BoolChip ok={m.is_active} yes="active" no="deactivated" />}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section className="panel">
        <h2>Invite by email</h2>
        {!orgAdmin ? <p className="note note-info">Inviting people requires organization admin rights. Ask an organization owner or admin.</p> : (
          <>
            <form className="invite-form" onSubmit={(e) => { e.preventDefault(); void invite.run(); }}>
              <Field label="Email" required><input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="person@company.com" /></Field>
              <Field label="Organization role">
                <select value={invOrgRole} onChange={(e) => setInvOrgRole(e.target.value)}>
                  <option value="member">member</option>
                  <option value="admin">admin</option>
                  {orgRole === 'owner' && <option value="owner">owner</option>}
                </select>
              </Field>
              <div className="field">
                <span className="field-label">Project roles</span>
                <div className="chip-row">
                  {ROLES.map((r) => (
                    <label key={r} className="check"><input type="checkbox" checked={invRoles.has(r)} onChange={() => setInvRoles((s) => { const n = new Set(s); if (n.has(r)) n.delete(r); else n.add(r); return n; })} /> {r}</label>
                  ))}
                </div>
              </div>
              <button className="btn primary" type="submit" disabled={invite.busy || !email.trim()}>{invite.busy ? 'Inviting…' : 'Send invitation'}</button>
            </form>
            <ErrorNote error={invite.error} />
            {invited && (
              <div className={`note ${invited.email_delivered ? 'note-ok' : 'note-warn'}`} role="status">
                Invitation for {invited.email} saved. {invited.email_delivered ? (invited.email_mode === 'dev_mailbox' ? 'Dev mode: the email was captured in the dev mailbox, not sent.' : 'The email was sent.') : invited.note}
              </div>
            )}
            <h3>Pending invitations</h3>
            {invites.loading && !invites.data && <Loading />}
            {invites.error && <ErrorNote error={invites.error} />}
            {invites.data && pendingInv.length === 0 && <p className="muted">No pending invitations.</p>}
            {pendingInv.length > 0 && (
              <table className="table">
                <thead><tr><th>Email</th><th>Org role</th><th>Project roles</th><th>Expires</th><th /></tr></thead>
                <tbody>
                  {pendingInv.map((i) => (
                    <tr key={i.id}>
                      <td>{i.email}</td>
                      <td>{i.org_role}</td>
                      <td>{i.project_id ? i.project_roles.join(', ') || '–' : <span className="muted">organization only</span>}</td>
                      <td>{fmtDate(i.expires_at)}</td>
                      <td className="right"><button className="btn small danger" onClick={() => setRevoking(i)}>Revoke</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {invites.data && invites.data.some((i) => i.status !== 'pending') && (
              <details className="small">
                <summary className="muted">Past invitations</summary>
                <table className="table compact">
                  <tbody>{invites.data.filter((i) => i.status !== 'pending').map((i) => <tr key={i.id}><td>{i.email}</td><td><StateChip state={i.status === 'accepted' ? 'accepted' : i.status} /></td><td className="muted">{fmtDate(i.created_at)}</td></tr>)}</tbody>
                </table>
              </details>
            )}
          </>
        )}
      </section>
      {revoking && (
        <Confirm title={`Revoke the invitation for ${revoking.email}?`} confirmLabel="Revoke" danger busy={revoke.busy} error={revoke.error} onConfirm={() => revoke.run()} onClose={() => setRevoking(null)}>
          <p>The emailed link stops working. You can invite the person again later.</p>
        </Confirm>
      )}
    </>
  );
}

// ------------------------------------------------------------------ JSON editing helpers
function parseJson<T>(text: string): { value: T | null; error: string | null } {
  try {
    const v = JSON.parse(text);
    if (!v || typeof v !== 'object' || Array.isArray(v)) return { value: null, error: 'The definition must be a JSON object.' };
    return { value: v as T, error: null };
  } catch (e) {
    return { value: null, error: `Invalid JSON: ${(e as Error).message}` };
  }
}

function SchemaSummary({ d }: { d: TaskSchema }) {
  return (
    <div className="summary">
      <h4>Episode fields ({(d.episode_fields || []).length})</h4>
      <ul className="plain">
        {(d.episode_fields || []).map((f) => (
          <li key={f.key}><strong>{f.label || f.key}</strong> <Chip tone="slate">{f.type}</Chip>{f.required && <Chip tone="amber">required</Chip>} {f.options && <span className="muted small">{f.options.join(' · ')}</span>}</li>
        ))}
        {!(d.episode_fields || []).length && <li className="muted">none</li>}
      </ul>
      <h4>Tracks ({(d.tracks || []).length})</h4>
      <ul className="plain">
        {(d.tracks || []).map((t) => (
          <li key={t.key}>
            <span className="swatch" style={{ background: t.color || '#868e96' }} aria-hidden /> <strong>{t.label || t.key}</strong> <Chip tone="slate">{t.type}</Chip>
            {!EDITOR_TYPES.has(t.type) && <Chip tone="gray" title="Stored, validated and exported; shown read-only (no editor yet)">read-only type</Chip>}
            {t.required && <Chip tone="amber">required</Chip>}
            {t.type === 'segment' && !t.allow_overlap && <Chip tone="gray">no overlap</Chip>}
            {' '}<span className="muted small">{(t.labels || []).length ? t.labels!.join(' · ') : 'free-text labels'}</span>
          </li>
        ))}
        {!(d.tracks || []).length && <li className="muted">none</li>}
      </ul>
      <h4>Rules ({(d.rules || []).length})</h4>
      <ul className="plain">
        {(d.rules || []).map((r, i) => <li key={i} className="mono small">{JSON.stringify(r)}</li>)}
        {!(d.rules || []).length && <li className="muted">none</li>}
      </ul>
    </div>
  );
}

function SchemasTab({ project }: { project: Project }) {
  const tasks = useApi<TaskDef[]>(`/api/projects/${project.id}/tasks`);
  const [sel, setSel] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const task = tasks.data?.find((t) => t.id === sel) || tasks.data?.[0] || null;
  if (tasks.loading && !tasks.data) return <Loading />;
  if (tasks.error && !tasks.data) return <ErrorState error={tasks.error} onRetry={tasks.reload} what="task schemas" needRole="admin" />;
  return (
    <div className="split">
      <aside className="panel list-panel">
        <div className="panel-head"><h2>Tasks</h2><button className="btn small" onClick={() => setCreating(true)}>New task</button></div>
        <ul className="nav-list">
          {(tasks.data || []).map((t) => (
            <li key={t.id}><button className={!creating && task?.id === t.id ? 'active' : ''} onClick={() => { setSel(t.id); setCreating(false); }}>{t.name}<span className="muted small"> v{t.schemas[0]?.version}</span></button></li>
          ))}
        </ul>
        {!(tasks.data || []).length && <p className="muted small">No task definitions.</p>}
      </aside>
      {creating ? (
        <DefEditor
          key="new"
          kind="schema"
          title="New task"
          name=""
          instructions=""
          definition={task?.schemas[0]?.definition || { format: 'das.schema/v1', episode_fields: [], tracks: [], rules: [] }}
          onCancel={() => setCreating(false)}
          save={async (name, instructions, definition) => {
            const t = await post<TaskDef>(`/api/projects/${project.id}/tasks`, { name, instructions, definition });
            await tasks.reload();
            setSel(t.id);
            setCreating(false);
          }}
        />
      ) : task ? (
        <TaskView key={task.id} task={task} onSaved={tasks.reload} />
      ) : <Empty title="No task schema">Create a task to define what annotators label.</Empty>}
    </div>
  );
}

function TaskView({ task, onSaved }: { task: TaskDef; onSaved: () => Promise<void> }) {
  const [vid, setVid] = useState(task.schemas[0]?.id);
  const [editing, setEditing] = useState(false);
  const v = task.schemas.find((s) => s.id === vid) || task.schemas[0];
  if (editing) {
    return (
      <DefEditor
        kind="schema"
        title={`New schema version for “${task.name}” (will be v${(task.schemas[0]?.version || 0) + 1})`}
        name={task.name}
        instructions={task.instructions}
        definition={v?.definition || {}}
        onCancel={() => setEditing(false)}
        save={async (name, instructions, definition) => {
          await post(`/api/tasks/${task.id}/schemas`, { name, instructions, definition });
          await onSaved();
          setEditing(false);
        }}
      />
    );
  }
  return (
    <section className="panel grow">
      <div className="panel-head">
        <h2>{task.name}</h2>
        <div className="page-actions">
          <label className="inline-field">
            <span className="sr-only">Version</span>
            <select value={v?.id} onChange={(e) => setVid(e.target.value)}>
              {task.schemas.map((s) => <option key={s.id} value={s.id}>v{s.version}{s.id === task.current_schema_id ? ' (current)' : ''} · {fmtDate(s.created_at)}</option>)}
            </select>
          </label>
          <button className="btn primary" onClick={() => setEditing(true)}>New version…</button>
        </div>
      </div>
      {task.instructions && <p>{task.instructions}</p>}
      <p className="muted small">Schemas are immutable: editing creates a new version. Existing batches keep the version they were created with; new batches use the current one.</p>
      {v && (
        <div className="grid2">
          <SchemaSummary d={v.definition} />
          <pre className="code tall">{JSON.stringify(v.definition, null, 2)}</pre>
        </div>
      )}
    </section>
  );
}

function PolicySummary({ d }: { d: PolicyDef }) {
  const r = d.routing || {};
  return (
    <div className="summary">
      {d.note && <p className="note note-info">{d.note}</p>}
      <h4>Routing</h4>
      <table className="table compact kv">
        <tbody>
          {Object.entries(r).map(([k, v]) => (
            <tr key={k}><th scope="row">{humanize(k)}</th><td className="mono">{Array.isArray(v) ? v.join(', ') || '—' : typeof v === 'boolean' ? (v ? 'yes' : 'no') : String(v)}</td></tr>
          ))}
        </tbody>
      </table>
      <h4>Batch thresholds</h4>
      <table className="table compact">
        <thead><tr><th>Metric</th><th>Rule</th><th>If it fails</th></tr></thead>
        <tbody>
          {(d.batch?.thresholds || []).map((t, i) => <tr key={i}><th scope="row">{humanize(t.metric)}</th><td className="mono">{t.op} {t.value}</td><td><StateChip state={t.on_fail || 'rework'} /></td></tr>)}
          {!(d.batch?.thresholds || []).length && <tr><td colSpan={3} className="muted">none</td></tr>}
        </tbody>
      </table>
      <p className="muted small">Every episode must be resolved before the gate runs: {d.batch?.require_all_resolved === false ? 'no' : 'yes'}.</p>
    </div>
  );
}

function PoliciesTab({ project }: { project: Project }) {
  const policies = useApi<Policy[]>(`/api/projects/${project.id}/policies`);
  const [sel, setSel] = useState<string | null>(null);
  const [mode, setMode] = useState<'view' | 'new' | 'version'>('view');
  const [vid, setVid] = useState<string | null>(null);
  const pol = policies.data?.find((p) => p.id === sel) || policies.data?.[0] || null;
  const v = pol?.versions.find((x) => x.id === vid) || pol?.versions[0];
  if (policies.loading && !policies.data) return <Loading />;
  if (policies.error && !policies.data) return <ErrorState error={policies.error} onRetry={policies.reload} what="QA policies" needRole="admin" />;
  return (
    <div className="split">
      <aside className="panel list-panel">
        <div className="panel-head"><h2>Policies</h2><button className="btn small" onClick={() => setMode('new')}>New policy</button></div>
        <ul className="nav-list">
          {(policies.data || []).map((p) => (
            <li key={p.id}><button className={mode !== 'new' && pol?.id === p.id ? 'active' : ''} onClick={() => { setSel(p.id); setVid(null); setMode('view'); }}>{p.name}<span className="muted small"> v{p.versions[0]?.version}</span></button></li>
          ))}
        </ul>
      </aside>
      {mode === 'new' && (
        <DefEditor
          key="new"
          kind="policy"
          title="New QA policy"
          name=""
          definition={pol?.versions[0]?.definition || {}}
          onCancel={() => setMode('view')}
          save={async (name, _i, definition) => {
            const p = await post<Policy>(`/api/projects/${project.id}/policies`, { name, definition });
            await policies.reload();
            setSel(p.id);
            setMode('view');
          }}
        />
      )}
      {mode === 'version' && pol && (
        <DefEditor
          key={`v-${pol.id}`}
          kind="policy"
          title={`New version of “${pol.name}” (will be v${(pol.versions[0]?.version || 0) + 1})`}
          name={pol.name}
          definition={v?.definition || {}}
          onCancel={() => setMode('view')}
          save={async (name, _i, definition) => {
            await post(`/api/policies/${pol.id}/versions`, { name, definition });
            await policies.reload();
            setVid(null);
            setMode('view');
          }}
        />
      )}
      {mode === 'view' && (pol && v ? (
        <section className="panel grow">
          <div className="panel-head">
            <h2>{pol.name}</h2>
            <div className="page-actions">
              <label className="inline-field">
                <span className="sr-only">Version</span>
                <select value={v.id} onChange={(e) => setVid(e.target.value)}>
                  {pol.versions.map((s) => <option key={s.id} value={s.id}>v{s.version}{s.id === pol.current_version_id ? ' (current)' : ''} · {fmtDate(s.created_at)}</option>)}
                </select>
              </label>
              <button className="btn primary" onClick={() => setMode('version')}>New version…</button>
            </div>
          </div>
          <p className="note note-warn">The numbers in a new policy are <strong>example defaults</strong>, not a universal quality standard. Tune them per project. Agreement alone is not proof of correctness.</p>
          <div className="grid2">
            <PolicySummary d={v.definition} />
            <pre className="code tall">{JSON.stringify(v.definition, null, 2)}</pre>
          </div>
        </section>
      ) : <Empty title="No QA policy">Batches without a policy use the built-in example defaults.</Empty>)}
    </div>
  );
}

const METRICS = ['schema_completeness', 'episode_pass_rate', 'first_pass_rate', 'residual_critical_defect_rate', 'residual_major_defect_rate', 'found_critical_defect_rate', 'found_major_defect_rate', 'indeterminate_rate', 'human_review_coverage', 'review_coverage', 'adjudication_rate', 'rework_rate', 'reviewer_agreement_rate'];

/** JSON editor for a schema / policy definition with live parse errors, a readable summary and server validation errors. */
function DefEditor({ kind, title, name: name0, instructions: ins0, definition, save, onCancel }: {
  kind: 'schema' | 'policy'; title: string; name: string; instructions?: string; definition: object;
  save: (name: string, instructions: string, definition: object) => Promise<void>; onCancel: () => void;
}) {
  const [name, setName] = useState(name0);
  const [instructions, setInstructions] = useState(ins0 || '');
  const [text, setText] = useState(() => JSON.stringify(definition, null, 2));
  const parsed = useMemo(() => parseJson<Record<string, unknown>>(text), [text]);
  const act = useAction(async () => {
    if (!parsed.value) return;
    await save(name.trim(), instructions, parsed.value);
  });
  const pol = kind === 'policy' && parsed.value ? (parsed.value as unknown as PolicyDef) : null;
  const thresholds: Threshold[] = pol?.batch?.thresholds || [];
  const setThresholds = (next: Threshold[]) => {
    if (!pol) return;
    setText(JSON.stringify({ ...pol, batch: { ...(pol.batch || {}), thresholds: next } }, null, 2));
  };
  return (
    <section className="panel grow">
      <div className="panel-head">
        <h2>{title}</h2>
        <div className="page-actions">
          <button className="btn" onClick={onCancel} disabled={act.busy}>Cancel</button>
          <button className="btn primary" onClick={() => act.run()} disabled={act.busy || !name.trim() || !parsed.value}>{act.busy ? 'Validating…' : 'Save as new version'}</button>
        </div>
      </div>
      <ErrorNote error={act.error} />
      <div className="grid2">
        <div>
          <Field label="Name" required><input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} /></Field>
          {kind === 'schema' && <Field label="Instructions for annotators"><textarea rows={2} value={instructions} onChange={(e) => setInstructions(e.target.value)} /></Field>}
          {kind === 'policy' && pol && (
            <div className="field">
              <span className="field-label">Batch thresholds <span className="muted">(example defaults — tune per project)</span></span>
              <table className="table compact thresholds">
                <thead><tr><th>Metric</th><th>Op</th><th>Value</th><th>If it fails</th><th /></tr></thead>
                <tbody>
                  {thresholds.map((t, i) => {
                    const upd = (p: Partial<Threshold>) => setThresholds(thresholds.map((x, k) => (k === i ? { ...x, ...p } : x)));
                    return (
                      <tr key={i}>
                        <td>
                          <select aria-label="Metric" value={t.metric} onChange={(e) => upd({ metric: e.target.value })}>
                            {!METRICS.includes(t.metric) && <option>{t.metric}</option>}
                            {METRICS.map((m) => <option key={m}>{m}</option>)}
                          </select>
                        </td>
                        <td><select aria-label="Operator" value={t.op} onChange={(e) => upd({ op: e.target.value })}>{['>=', '<=', '>', '<', '=='].map((o) => <option key={o}>{o}</option>)}</select></td>
                        <td><input aria-label="Value" className="narrow" type="number" step={0.01} value={t.value} onChange={(e) => upd({ value: e.target.value === '' ? (NaN as number) : Number(e.target.value) })} /></td>
                        <td><select aria-label="On fail" value={t.on_fail || 'rework'} onChange={(e) => upd({ on_fail: e.target.value as 'rework' | 'reject' })}><option>rework</option><option>reject</option></select></td>
                        <td><button className="btn small ghost" onClick={() => setThresholds(thresholds.filter((_, k) => k !== i))} aria-label="Remove threshold">Remove</button></td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <button className="btn small" onClick={() => setThresholds([...thresholds, { metric: 'episode_pass_rate', op: '>=', value: 0.9, on_fail: 'rework' }])}>Add threshold</button>
            </div>
          )}
          <Field label="Definition (JSON)" hint={kind === 'schema' ? 'episode_fields[], tracks[] (type: segment · event · caption · frame_label · bbox have editors; other types are stored read-only), rules[].' : 'routing{…} and batch{require_all_resolved, thresholds[]}. The table above edits batch.thresholds.'}>
            <textarea className="code-input" rows={22} spellCheck={false} value={text} onChange={(e) => setText(e.target.value)} aria-invalid={!!parsed.error} />
          </Field>
          {parsed.error && <p className="note note-error" role="alert">{parsed.error}</p>}
        </div>
        <div>
          <h3>Summary</h3>
          {parsed.value ? (kind === 'schema' ? <SchemaSummary d={parsed.value as TaskSchema} /> : pol && pol.routing && pol.batch ? <PolicySummary d={pol} /> : <p className="muted">A policy needs “routing” and “batch” sections.</p>) : <p className="muted">Fix the JSON to see a summary.</p>}
          <p className="muted small">The server validates the definition when you save; problems are listed at the top.</p>
        </div>
      </div>
    </section>
  );
}

// ------------------------------------------------------------------ settings
function SettingsTab({ project, onSaved }: { project: Project; onSaved: () => Promise<void> }) {
  const { reloadMe } = useSession();
  const s = project.settings || {};
  const [name, setName] = useState(project.name);
  const [description, setDescription] = useState(project.description || '');
  const [license, setLicense] = useState(typeof s.data_license === 'string' ? s.data_license : '');
  const [commercial, setCommercial] = useState<'' | 'yes' | 'no'>(s.commercial_use === true ? 'yes' : s.commercial_use === false ? 'no' : '');
  const [note, setNote] = useState(typeof s.commercial_use_note === 'string' ? s.commercial_use_note : '');
  const [savedAt, setSavedAt] = useState<Date | null>(null);
  const [externalAi, setExternalAi] = useState(s.external_ai !== false);
  const save = useAction(async () => {
    const settings: Record<string, unknown> = { ...s, data_license: license.trim(), commercial_use_note: note.trim(), external_ai: externalAi };
    if (commercial === '') delete settings.commercial_use;
    else settings.commercial_use = commercial === 'yes';
    await patch(`/api/projects/${project.id}`, { name: name.trim(), description, settings });
    setSavedAt(new Date());
    await onSaved();
    await reloadMe();
  });
  return (
    <section className="panel narrow">
      <h2>Project settings</h2>
      <Field label="Name" required><input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} /></Field>
      <Field label="Description"><textarea rows={3} value={description} onChange={(e) => setDescription(e.target.value)} /></Field>
      <Field label="Data license" hint="Where the episode data comes from and under which license it may be used."><input value={license} onChange={(e) => setLicense(e.target.value)} placeholder="e.g. customer-owned, contract #…; CC BY 4.0; internal only" /></Field>
      <Field label="Commercial use permitted">
        <select value={commercial} onChange={(e) => setCommercial(e.target.value as '' | 'yes' | 'no')}>
          <option value="">not stated</option><option value="yes">yes</option><option value="no">no</option>
        </select>
      </Field>
      <Field label="Commercial-use note" hint="Restrictions, attribution requirements, expiry."><textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} /></Field>
      <div className="toggle-row">
        <div>
          <strong>External AI</strong>
          <p className="muted small">Allow AI agents to send sampled video frames and annotations of this project to outside model providers (OpenRouter, Anthropic, an OpenAI-compatible endpoint). Switch off when the data terms forbid sharing with model providers; agents on the built-in mock still work. Takes effect when you save.</p>
        </div>
        <button type="button" className={`switch-btn${externalAi ? ' on' : ''}`} aria-pressed={externalAi} onClick={() => setExternalAi(!externalAi)}>{externalAi ? 'ON' : 'OFF'}</button>
      </div>
      <ErrorNote error={save.error} />
      <p>
        <button className="btn primary" onClick={() => save.run()} disabled={save.busy || !name.trim()}>{save.busy ? 'Saving…' : 'Save settings'}</button>
        {savedAt && !save.busy && !save.error && <span className="muted small" role="status"> Saved {savedAt.toLocaleTimeString()}</span>}
      </p>
    </section>
  );
}

// ------------------------------------------------------------------ integrations
function IntegrationsTab({ project }: { project: Project }) {
  const integ = useApi<Integrations>(`/api/projects/${project.id}/integrations`);
  if (integ.loading && !integ.data) return <Loading />;
  if (integ.error && !integ.data) return <ErrorState error={integ.error} onRetry={integ.reload} what="integrations" needRole="admin" />;
  if (!integ.data) return null;
  const d = integ.data;
  const Cfg = ({ ok }: { ok: boolean }) => (ok ? <Chip tone="green">✓ configured</Chip> : <Chip tone="gray">not configured</Chip>);
  return (
    <>
      <p className="muted">Status only. Secrets live in environment variables on the server and are never shown or stored here.</p>
      <div className="cards wide">
        <article className="card">
          <h3>Email (sign-in links)</h3>
          <p><Chip tone={d.email.mode === 'resend' ? 'green' : d.email.mode === 'dev_mailbox' ? 'amber' : 'red'}>{d.email.mode}</Chip></p>
          <p className="muted small">{d.email.note}</p>
        </article>
        <article className="card">
          <h3>Machine reviewers</h3>
          <table className="table compact">
            <thead><tr><th>Reviewer</th><th>Enabled</th><th>Available</th></tr></thead>
            <tbody>
              {d.machine_reviewers.map((r) => (
                <tr key={r.name}>
                  <th scope="row">{r.name}</th>
                  <td><BoolChip ok={r.enabled} yes="enabled" no="off" /></td>
                  <td>{r.available ? <Chip tone="green">✓ available</Chip> : <><Chip tone="red">✕ unavailable</Chip><div className="muted small">{r.reason}</div></>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </article>
        <article className="card">
          <h3>VLM reviewer</h3>
          <p><Cfg ok={d.vlm.configured} /></p>
          <p className="muted small">Provider: {d.vlm.provider || '—'} · model: {d.vlm.model || '—'}</p>
        </article>
        <article className="card">
          <h3>Argus</h3>
          <p><Cfg ok={d.argus.configured} /> {d.argus.mode && <Chip tone="slate">{d.argus.mode}</Chip>}</p>
          <p className="muted small">{d.argus.note}</p>
        </article>
        <article className="card">
          <h3>CVAT</h3>
          <p><Cfg ok={d.cvat.configured} /></p>
        </article>
        <article className="card">
          <h3>Snowflake</h3>
          <p><Cfg ok={d.snowflake.configured} /> <BoolChip ok={d.snowflake.enabled} yes="enabled" no="disabled" /></p>
        </article>
      </div>
      {Object.keys(d.project_configs).length > 0 && (
        <section className="panel">
          <h2>Project-level configuration</h2>
          <pre className="code">{JSON.stringify(d.project_configs, null, 2)}</pre>
        </section>
      )}
    </>
  );
}
