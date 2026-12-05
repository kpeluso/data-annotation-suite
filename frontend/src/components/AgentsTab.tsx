'use client';
// AI agents: set-up wizard, list with spend, and the searchable activity log (runs + events, with failure reasons).
import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { del, patch, post } from '@/lib/api';
import { useAction, useApi } from '@/lib/useApi';
import type { Agent, AgentEvent, AgentModel, AgentOptions, AgentRole, AgentRun, AgentSettingSpec, AgentSettings, Project } from '@/lib/types';
import { Chip, Confirm, Empty, ErrorNote, ErrorState, Field, Loading, Modal, Tabs } from '@/components/ui';
import { fmtAgo, fmtDate, humanize } from '@/lib/format';

const ROLE_INFO: Record<AgentRole, { title: string; does: string }> = {
  annotator: { title: 'Annotator', does: 'Watches sampled frames of an episode and produces the annotation (episode fields, segments, events, captions, boxes). Its work is validated like a person’s and then goes to review.' },
  reviewer: { title: 'Reviewer', does: 'First records its own independent pass without seeing the annotation, then judges the annotation: approve, reject with findings, or uncertain.' },
  adjudicator: { title: 'Adjudicator', does: 'Runs only when annotator and reviewer disagree. Decides who is right, corrects the annotation, or hands over to a person when unsure.' },
};
const STATUS_TONE: Record<string, string> = { queued: 'slate', running: 'blue', retrying: 'amber', succeeded: 'green', failed: 'red', needs_human: 'orange', skipped: 'gray' };
const STATUS_LABEL: Record<string, string> = { needs_human: 'needs a person' };
const ACTIVE = new Set(['queued', 'running', 'retrying']);
const usd = (v: number, d = 2) => `$${v.toFixed(d)}`;
const price = (m: { input_per_mtok: number; output_per_mtok: number }) => (m.input_per_mtok === 0 && m.output_per_mtok === 0 ? 'free' : `$${m.input_per_mtok} in / $${m.output_per_mtok} out per million tokens`);

export function RunStatus({ status }: { status: string }) {
  return <Chip tone={STATUS_TONE[status] || 'gray'}>{STATUS_LABEL[status] || status}</Chip>;
}

/** Very rough cost of one episode for this role: frames x ~700 tokens + prompt, ~2.5k output tokens per call. */
function estimate(role: AgentRole, frames: number, p: { input_per_mtok: number; output_per_mtok: number }): number {
  const calls = role === 'reviewer' ? 2 : 1;
  return calls * ((frames * 700 + 4000) * p.input_per_mtok + 2500 * p.output_per_mtok) / 1e6;
}

export default function AgentsTab({ project, onProjectChanged }: { project: Project; onProjectChanged: () => Promise<void> }) {
  const [view, setView] = useState('agents');
  const [openRun, setOpenRun] = useState<string | null>(null);
  const agents = useApi<Agent[]>(`/api/projects/${project.id}/agents`, { pollMs: 5000, pollWhile: (d) => d.some((a) => ACTIVE.has(a.stats?.last_run?.status || '')) });
  const options = useApi<AgentOptions>(`/api/projects/${project.id}/agent-options`);
  const [editing, setEditing] = useState<Agent | 'new' | null>(null);
  const [logAgent, setLogAgent] = useState('');
  useEffect(() => {
    const run = new URLSearchParams(window.location.search).get('run');
    if (run) { setView('log'); setOpenRun(run); }
  }, []);

  return (
    <>
      <Tabs small value={view} onChange={setView} tabs={[{ key: 'agents', label: 'Agents' }, { key: 'log', label: 'Activity log' }]} />
      {view === 'agents' && (
        <AgentList project={project} agents={agents} options={options.data} onPolicyChanged={async () => { await onProjectChanged(); await options.reload(); }} onNew={() => setEditing('new')} onEdit={setEditing}
          onLog={(a) => { setLogAgent(a.id); setView('log'); }} />
      )}
      {view === 'log' && <ActivityLog project={project} agents={agents.data || []} agentId={logAgent} setAgentId={setLogAgent} onOpenRun={setOpenRun} />}
      {editing && options.data && (
        <AgentWizard project={project} options={options.data} agent={editing === 'new' ? null : editing} onClose={() => setEditing(null)}
          onSaved={() => { setEditing(null); void agents.reload(); void options.reload(); }} />
      )}
      {editing && !options.data && <Modal title="AI agent" onClose={() => setEditing(null)}>{options.error ? <ErrorNote error={options.error} /> : <Loading />}</Modal>}
      {openRun && <RunDetail runId={openRun} onClose={() => setOpenRun(null)} onRetried={(id) => { setOpenRun(id); void agents.reload(); }} />}
    </>
  );
}

// ------------------------------------------------------------------ list
function AgentList({ project, agents, options, onPolicyChanged, onNew, onEdit, onLog }: {
  project: Project; onPolicyChanged: () => Promise<void>; agents: ReturnType<typeof useApi<Agent[]>>; options: AgentOptions | undefined; onNew: () => void; onEdit: (a: Agent) => void; onLog: (a: Agent) => void;
}) {
  const [testing, setTesting] = useState<string | null>(null);
  const [tested, setTested] = useState<{ id: string; ok: boolean; message: string } | null>(null);
  const test = useAction(async (a: Agent) => {
    setTesting(a.id);
    setTested(null);
    const r = await post<{ ok: boolean; message: string }>(`/api/agents/${a.id}/test`);
    setTested({ id: a.id, ok: r.ok, message: r.message });
    await agents.reload();
  });
  const toggle = useAction(async (a: Agent) => {
    await patch(`/api/agents/${a.id}`, { enabled: !a.enabled });
    await agents.reload();
  });
  // "External AI" is a project setting; it can be changed right here as well as under Project settings
  const [policy, setPolicy] = useState<boolean | null>(null);
  const setExternal = useAction(async () => {
    if (policy === null) return;
    await patch(`/api/projects/${project.id}`, { name: project.name, description: project.description || '', settings: { ...(project.settings || {}), external_ai: policy } });
    setPolicy(null);
    await onPolicyChanged();
  });
  const license = typeof project.settings?.data_license === 'string' ? project.settings.data_license : '';
  const [removing, setRemoving] = useState<Agent | null>(null);
  const remove = useAction(async () => {
    if (!removing) return;
    await del(`/api/agents/${removing.id}`);
    setRemoving(null);
    await agents.reload();
  });
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>AI agents</h2>
        <button className="btn primary" onClick={onNew}>New agent</button>
      </div>
      <p className="muted small">
        An agent is an AI model set up to do one part of the work: annotate, review or adjudicate. Once created it appears next to people in the
        assignment dialogs of a batch (Batch → Episodes → Assign / Bulk assign). Assigning an episode to an agent starts it; everything it does is recorded in the activity log.
      </p>
      {options && !options.external_ai_allowed && (
        <div className="note note-warn">
          Outside AI providers are switched off for this project, so only agents on the built-in mock can run here. Agents on real models cannot be assigned.
          <div className="under"><button className="btn small" onClick={() => setPolicy(true)}>Allow outside AI providers…</button><span className="muted">Also under Project settings → External AI.</span></div>
        </div>
      )}
      {options && options.external_ai_allowed && (
        <p className="muted small">Outside AI providers are allowed for this project: agents on real models send sampled frames and annotations to their provider. <button className="linkish" onClick={() => setPolicy(false)}>Switch off</button></p>
      )}
      {policy !== null && (
        <Confirm title={policy ? 'Allow outside AI providers for this project?' : 'Switch outside AI providers off?'} confirmLabel={policy ? 'Allow' : 'Switch off'} danger={policy}
          busy={setExternal.busy} error={setExternal.error} onConfirm={() => setExternal.run()} onClose={() => { setPolicy(null); setExternal.clearError(); }}>
          {policy ? (
            <>
              <p>Agents on real models will send sampled video frames, task instructions and annotations of “{project.name}” to their model provider (OpenRouter, Anthropic or the endpoint you configured). Only allow this if the data terms permit it.</p>
              {license && <p className="note note-warn"><strong>Data licence recorded for this project:</strong> {license}</p>}
            </>
          ) : <p>Agents on real models can no longer be assigned or run in “{project.name}”. Runs in progress fail with the reason <span className="mono">external_ai_not_allowed</span>. Mock agents are unaffected.</p>}
          <p className="muted small">The change is recorded in the audit log.</p>
        </Confirm>
      )}
      {options && <p className="muted small">Agents that use the server’s own API key share a server-wide cap: {usd(options.server.spent_usd)} of {usd(options.server.spend_cap_usd)} used. Agents with their own key are limited only by their own spend limit.</p>}
      {agents.loading && !agents.data && <Loading />}
      {agents.error && !agents.data && <ErrorState error={agents.error} onRetry={agents.reload} what="agents" needRole="admin" />}
      <ErrorNote error={test.error} /><ErrorNote error={toggle.error} />
      {agents.data && agents.data.length === 0 && (
        <Empty title="No agents yet" action={<button className="btn primary" onClick={onNew}>Create the first agent</button>}>
          Create an annotator, a reviewer and an adjudicator to run a batch without people. Suggested models and limits are pre-filled; the built-in mock lets you try the pipeline for free.
        </Empty>
      )}
      {agents.data && agents.data.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Agent</th><th>Model</th><th>API key</th><th>Spend</th><th>Work</th><th>On</th><th /></tr></thead>
            <tbody>
              {agents.data.map((a) => {
                const frac = a.spend_limit_usd > 0 ? Math.min(a.spent_usd / a.spend_limit_usd, 1) : 1;
                const by = a.stats?.by_status || {};
                const problems = (by.failed || 0) + (by.needs_human || 0);
                const last = a.stats?.last_run;
                return (
                  <tr key={a.id}>
                    <td><strong>{a.name}</strong><div><Chip tone="teal">{ROLE_INFO[a.role].title}</Chip></div></td>
                    <td><span className="mono small">{a.model}</span><div className="muted small">{options?.providers.find((p) => p.key === a.provider)?.label || a.provider} · {price(a.price)}{!a.price.known && ' (assumed; set prices in the settings)'}</div></td>
                    <td>
                      {a.provider === 'mock' ? <span className="muted">not needed</span> : a.has_own_key ? <>own key <span className="mono small">{a.key_hint}</span></>
                        : a.server_key_available ? 'server key' : <Chip tone="red" title="No key is configured on the server for this provider and the agent has none of its own">no key</Chip>}
                    </td>
                    <td>
                      <span className="mono">{usd(a.spent_usd)}</span> <span className="muted">of {usd(a.spend_limit_usd)}</span>
                      <div className={`meter${frac >= 1 ? ' full' : frac >= 0.8 ? ' warn' : ''}`}><span style={{ width: `${frac * 100}%` }} /></div>
                    </td>
                    <td>
                      {a.stats?.runs ? <>{by.succeeded || 0} done{problems > 0 && <>, <button className="linkish" onClick={() => onLog(a)}>{problems} problem(s)</button></>}</> : <span className="muted">no runs yet</span>}
                      <div className="muted small">{a.stats?.open_assignments || 0} episode(s) assigned{last && <> · last run <RunStatus status={last.status} /> {fmtAgo(last.at)}</>}</div>
                      {tested?.id === a.id && <div className={`note ${tested.ok ? 'note-ok' : 'note-error'}`} role="status">{tested.message}</div>}
                    </td>
                    <td><button className={`switch-btn${a.enabled ? ' on' : ''}`} onClick={() => toggle.run(a)} disabled={toggle.busy} aria-pressed={a.enabled} title={a.enabled ? 'Switch off: the agent stops taking work' : 'Switch on'}>{a.enabled ? 'ON' : 'OFF'}</button></td>
                    <td className="right nowrap">
                      <button className="btn small" onClick={() => test.run(a)} disabled={test.busy} title="One tiny call without video, to check the key and the model name">{test.busy && testing === a.id ? 'Testing…' : 'Test'}</button>{' '}
                      <button className="btn small" onClick={() => onEdit(a)}>Edit</button>{' '}
                      <button className="btn small" onClick={() => onLog(a)}>Log</button>{' '}
                      <button className="btn small danger" onClick={() => setRemoving(a)}>Archive</button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {removing && (
        <Confirm title={`Archive “${removing.name}”?`} confirmLabel="Archive agent" danger busy={remove.busy} error={remove.error} onConfirm={() => remove.run()} onClose={() => { setRemoving(null); remove.clearError(); }}>
          The agent disappears from the assignment dialogs and can no longer run. Its stored API key is deleted. The work it did and its log are kept.
        </Confirm>
      )}
      <p className="muted small">Project <strong>{project.name}</strong>: agents belong to one project and never sign in. Their submissions are marked as made by an AI agent everywhere, and the quality report counts their reviews separately from human review.</p>
    </section>
  );
}

// ------------------------------------------------------------------ wizard
const STEPS = ['Role', 'Model', 'Key & spend limit', 'Behaviour', 'Check & create'];

function AgentWizard({ project, options, agent, onClose, onSaved }: { project: Project; options: AgentOptions; agent: Agent | null; onClose: () => void; onSaved: () => void }) {
  const [step, setStep] = useState(agent ? 1 : 0);
  const [role, setRole] = useState<AgentRole>(agent?.role || 'annotator');
  const def = options.roles.find((r) => r.role === role)!;
  const [name, setName] = useState(agent?.name || '');
  const [provider, setProvider] = useState(agent?.provider || def.provider);
  const [model, setModel] = useState(agent?.model || def.model);
  const [baseUrl, setBaseUrl] = useState(agent?.base_url || '');
  const [keyMode, setKeyMode] = useState<'server' | 'own'>(agent?.has_own_key ? 'own' : 'server');
  const [apiKey, setApiKey] = useState('');
  const [limit, setLimit] = useState(String(agent?.spend_limit_usd ?? def.spend_limit_usd));
  const [settings, setSettings] = useState<AgentSettings>(agent ? { ...agent.effective_settings } : { ...def.settings });
  const [showAdv, setShowAdv] = useState(provider === 'openai_compatible');

  const prov = options.providers.find((p) => p.key === provider)!;
  const models = options.models[provider] || [];
  const known = models.find((m) => m.id === model);
  const ownRequired = prov.own_key_required || (!prov.server_key_available && provider !== 'mock');
  const useOwn = provider !== 'mock' && (ownRequired || keyMode === 'own');
  const inP = Number(settings.input_price_per_mtok), outP = Number(settings.output_price_per_mtok);
  const eff = { input_per_mtok: settings.input_price_per_mtok != null && settings.input_price_per_mtok !== '' && !Number.isNaN(inP) ? inP : known?.input_per_mtok ?? options.unknown_price.input_per_mtok,
    output_per_mtok: settings.output_price_per_mtok != null && settings.output_price_per_mtok !== '' && !Number.isNaN(outP) ? outP : known?.output_per_mtok ?? options.unknown_price.output_per_mtok };
  const perEpisode = estimate(role, Number(settings.max_frames) || 16, eff);
  const limitN = Number(limit);

  const pickRole = (r: AgentRole) => {
    const d = options.roles.find((x) => x.role === r)!;
    setRole(r); setProvider(d.provider); setModel(d.model); setSettings({ ...d.settings }); setLimit(String(d.spend_limit_usd));
    if (!name || Object.values(ROLE_INFO).some((x) => name === `AI ${x.title.toLowerCase()}`)) setName(`AI ${ROLE_INFO[r].title.toLowerCase()}`);
  };
  const pickProvider = (k: string) => {
    setProvider(k);
    const list = options.models[k] || [];
    setModel((list.find((m) => m.recommended_for.includes(role)) || list[0])?.id || '');
    setApiKey('');
    if (k === 'openai_compatible') setShowAdv(true);
  };
  useEffect(() => { if (!agent && !name) setName(`AI ${ROLE_INFO[role].title.toLowerCase()}`); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const problems: string[] = [];
  if (!name.trim()) problems.push('Give the agent a name.');
  if (!model.trim()) problems.push('Choose or type a model.');
  if (prov.needs_base_url && !baseUrl.trim()) problems.push('Enter the base URL of the endpoint.');
  if (useOwn && !apiKey.trim() && !(agent?.has_own_key && agent.provider === provider)) problems.push('Paste an API key for this provider.');
  if (Number.isNaN(limitN) || limitN < 0) problems.push('The spend limit must be a number of dollars.');
  // not a blocker: the agent can still be created or edited, it just cannot be assigned or run until the project allows it
  const warnExternal = provider !== 'mock' && !options.external_ai_allowed;

  const save = useAction(async () => {
    const clean: AgentSettings = {};
    for (const [k, v] of Object.entries(settings)) if (v !== '' && v !== null && v !== undefined) clean[k] = v;
    const body: Record<string, unknown> = { name: name.trim(), provider, model: model.trim(), base_url: prov.needs_base_url ? baseUrl.trim() : null, spend_limit_usd: limitN, settings: clean };
    if (useOwn && apiKey.trim()) body.api_key = apiKey.trim();
    if (agent) {
      if (!useOwn && agent.has_own_key) body.clear_api_key = true;
      await patch(`/api/agents/${agent.id}`, body);
    } else {
      await post(`/api/projects/${project.id}/agents`, { ...body, role });
    }
    onSaved();
  });

  const specs = options.settings.filter((s) => !s.roles || s.roles.includes(role));
  const last = step === STEPS.length - 1;
  return (
    <Modal wide title={agent ? `Edit “${agent.name}”` : 'New AI agent'} onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={save.busy}>Cancel</button>
          {step > (agent ? 1 : 0) && <button className="btn" onClick={() => setStep(step - 1)} disabled={save.busy}>Back</button>}
          {!last && <button className="btn primary" onClick={() => setStep(step + 1)}>Next</button>}
          {last && <button className="btn primary" onClick={() => save.run()} disabled={save.busy || problems.length > 0}>{save.busy ? 'Saving…' : agent ? 'Save changes' : 'Create agent'}</button>}
        </>
      }
    >
      <ol className="steps">{STEPS.map((s, i) => <li key={s} className={i === step ? 'on' : i < step ? 'done' : ''}>{i + 1}. {s}</li>)}</ol>

      {step === 0 && (
        <>
          <p>What should this agent do?</p>
          <div className="choice-list">
            {(Object.keys(ROLE_INFO) as AgentRole[]).map((r) => (
              <button key={r} type="button" className={`choice${role === r ? ' on' : ''}`} onClick={() => pickRole(r)} aria-pressed={role === r}>
                <strong>{ROLE_INFO[r].title}</strong><span className="muted">{ROLE_INFO[r].does}</span>
              </button>
            ))}
          </div>
          <p className="muted small">The role cannot be changed later. For a fully automated batch create one of each; use different models for the annotator and the reviewer so the review is a genuine second opinion.</p>
        </>
      )}

      {step === 1 && (
        <>
          <Field label="Name" required hint="Shown in assignment dialogs, on reviews and in the audit log."><input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} /></Field>
          <Field label="Provider">
            <select value={provider} onChange={(e) => pickProvider(e.target.value)}>
              {options.providers.map((p) => <option key={p.key} value={p.key}>{p.label}{p.key !== 'mock' && !p.own_key_required && !p.server_key_available ? ' (own key needed)' : ''}</option>)}
            </select>
          </Field>
          <p className="muted small">{prov.hint}</p>
          {prov.needs_base_url && <Field label="Base URL" required hint="For example https://api.openai.com/v1. Must be https and reachable from the server."><input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} placeholder="https://host/v1" /></Field>}
          {models.length > 0 && (
            <div className="choice-list cols" role="radiogroup" aria-label="Model">
              {models.slice(0, 40).map((m: AgentModel) => (
                <button key={m.id} type="button" className={`choice${model === m.id ? ' on' : ''}`} onClick={() => setModel(m.id)} role="radio" aria-checked={model === m.id}>
                  <strong>{m.name}{m.recommended_for.includes(role) && <span className="chip tiny tone-green">suggested for {role}s</span>}{m.free && <span className="chip tiny tone-sky">free</span>}</strong>
                  <span className="mono small">{m.id}</span>
                  <span className="muted">{price(m)}{m.note ? ` · ${m.note}` : ''}</span>
                </button>
              ))}
            </div>
          )}
          {provider !== 'mock' && (
            <Field label="Model id" required hint={known ? 'Picked from the list above; you can also type any model id the provider offers.' : `Not in the list: its price is unknown, so the spend limit assumes $${options.unknown_price.input_per_mtok} in / $${options.unknown_price.output_per_mtok} out per million tokens unless you set prices under Behaviour → Advanced. The model must accept images.`}>
              <input className="mono" value={model} onChange={(e) => setModel(e.target.value)} list="agent-models" />
              <datalist id="agent-models">{models.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}</datalist>
            </Field>
          )}
        </>
      )}

      {step === 2 && (
        <>
          {provider === 'mock' ? <p className="note note-info">The built-in mock needs no key and costs nothing. Nothing leaves this server.</p> : (
            <>
              <fieldset className="finding-form">
                <legend>API key</legend>
                <label className="check"><input type="radio" name="keymode" checked={!useOwn} disabled={ownRequired} onChange={() => setKeyMode('server')} /> Use the server’s key for {prov.label}
                  {ownRequired && <span className="muted"> — {prov.own_key_required ? 'not available for this provider' : 'none is configured on this server'}</span>}</label>
                {!useOwn && <p className="muted small">Shared with all agents that use the server key; together they stop at the server-wide cap ({usd(options.server.spent_usd)} of {usd(options.server.spend_cap_usd)} used).</p>}
                <label className="check"><input type="radio" name="keymode" checked={useOwn} onChange={() => setKeyMode('own')} /> Use my own key</label>
                {useOwn && (
                  <Field label="API key" hint={agent?.has_own_key && agent.provider === provider ? `A key is stored (${agent.key_hint}). Leave empty to keep it, or paste a new one to replace it.` : 'Stored encrypted on the server. It is never shown again, never logged, and only sent to this provider.'}>
                    <input type="password" autoComplete="off" value={apiKey} onChange={(e) => setApiKey(e.target.value)} placeholder={agent?.has_own_key ? 'unchanged' : 'paste the key'} />
                  </Field>
                )}
              </fieldset>
            </>
          )}
          <Field label="Spend limit for this agent (US$)" required hint="A hard stop: before every model call the worst-case cost of that call is reserved, and the call is refused if it would pass the limit. Raise it later to let the agent continue.">
            <input type="number" min={0} step="0.5" value={limit} onChange={(e) => setLimit(e.target.value)} />
          </Field>
          {provider !== 'mock' && (
            <p className="note note-info">
              Rough guide at {price(eff)}: about {usd(perEpisode, 3)} per episode, so {usd(limitN || 0)} covers roughly {perEpisode > 0 ? Math.floor((limitN || 0) / perEpisode).toLocaleString() : '∞'} episode(s).
              {role === 'reviewer' && ' A review is two calls (independent pass, then the judgement).'}{role === 'adjudicator' && ' Adjudication only runs on disputed episodes.'} This is an estimate, not a quote; the actual cost of every call is recorded in the log.
            </p>
          )}
        </>
      )}

      {step === 3 && (
        <>
          <p className="muted small">The suggested values are filled in. They can be changed at any time; a change applies to the next run.</p>
          {specs.filter((s) => !s.advanced).map((s) => <SettingField key={s.key} spec={s} value={settings[s.key]} onChange={(v) => setSettings({ ...settings, [s.key]: v })} />)}
          <button type="button" className="linkish" onClick={() => setShowAdv(!showAdv)}>{showAdv ? 'Hide' : 'Show'} advanced (prices)</button>
          {showAdv && specs.filter((s) => s.advanced).map((s) => <SettingField key={s.key} spec={s} value={settings[s.key]} onChange={(v) => setSettings({ ...settings, [s.key]: v })} />)}
        </>
      )}

      {step === 4 && (
        <>
          <table className="table kv compact">
            <tbody>
              <tr><th>Name</th><td>{name || <span className="muted">—</span>}</td></tr>
              <tr><th>Role</th><td>{ROLE_INFO[role].title}</td></tr>
              <tr><th>Model</th><td><span className="mono">{model}</span> via {prov.label}{prov.needs_base_url && <> at <span className="mono">{baseUrl}</span></>}</td></tr>
              <tr><th>Price used for the limit</th><td>{price(eff)}{!known && settings.input_price_per_mtok == null && provider !== 'mock' && ' (assumed: unknown model)'}</td></tr>
              <tr><th>API key</th><td>{provider === 'mock' ? 'not needed' : useOwn ? (apiKey ? 'own key (will be stored encrypted)' : 'own key (kept)') : 'server key'}</td></tr>
              <tr><th>Spend limit</th><td>{usd(limitN || 0)}{provider !== 'mock' && <> · about {usd(perEpisode, 3)} per episode</>}</td></tr>
              {specs.filter((s) => !s.advanced && s.type !== 'text').map((s) => <tr key={s.key}><th>{s.label}</th><td>{Array.isArray(settings[s.key]) ? (settings[s.key] as string[]).map(humanize).join(', ') : String(settings[s.key] ?? '—')}</td></tr>)}
            </tbody>
          </table>
          {provider !== 'mock' && <p className="muted small">When this agent runs, sampled frames of the episode video, the task instruction and the annotation are sent to {prov.label}. Do not assign it episodes whose terms forbid that.</p>}
          {warnExternal && <p className="note note-warn">Outside AI providers are switched off for this project, so this agent can be saved but not assigned or run until that is allowed (banner on the AI agents tab, or Project settings → External AI).</p>}
          {problems.length > 0 && <ul className="note note-error">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
          <ErrorNote error={save.error} />
          {!agent && problems.length === 0 && <p className="muted small">After creating it, use “Test” in the list to check the key and model with one tiny call, then assign episodes to it on a batch.</p>}
        </>
      )}
    </Modal>
  );
}

function SettingField({ spec, value, onChange }: { spec: AgentSettingSpec; value: AgentSettings[string]; onChange: (v: AgentSettings[string]) => void }) {
  if (spec.type === 'choices') {
    const cur = new Set(Array.isArray(value) ? value : []);
    return (
      <fieldset className="finding-form">
        <legend>{spec.label}</legend>
        {(spec.choices || []).map((c) => (
          <label key={c} className="check">
            <input type="checkbox" checked={cur.has(c)} onChange={() => { const n = new Set(cur); if (n.has(c)) n.delete(c); else n.add(c); onChange([...n]); }} /> {humanize(c)}
          </label>
        ))}
        <span className="field-hint">{spec.hint}</span>
      </fieldset>
    );
  }
  if (spec.type === 'text') return <Field label={spec.label} hint={spec.hint}><textarea rows={3} maxLength={spec.max} value={String(value ?? '')} onChange={(e) => onChange(e.target.value)} /></Field>;
  return (
    <Field label={spec.label} hint={`${spec.hint}${spec.min != null && spec.max != null ? ` (${spec.min}–${spec.max})` : ''}`}>
      <input type="number" min={spec.min} max={spec.max} step={spec.type === 'float' ? 0.05 : 1} value={value == null ? '' : String(value)}
        onChange={(e) => onChange(e.target.value === '' ? null : Number(e.target.value))} />
    </Field>
  );
}

// ------------------------------------------------------------------ activity log
function ActivityLog({ project, agents, agentId, setAgentId, onOpenRun }: { project: Project; agents: Agent[]; agentId: string; setAgentId: (v: string) => void; onOpenRun: (id: string) => void }) {
  const [mode, setMode] = useState<'runs' | 'events'>('runs');
  const [text, setText] = useState('');
  const [q, setQ] = useState('');
  const [filter, setFilter] = useState('');
  useEffect(() => { const t = setTimeout(() => setQ(text.trim()), 300); return () => clearTimeout(t); }, [text]);
  useEffect(() => setFilter(''), [mode]);
  const qs = useMemo(() => {
    const p = new URLSearchParams();
    if (q) p.set('q', q);
    if (agentId) p.set('agent_id', agentId);
    if (filter) p.set(mode === 'runs' ? 'status' : 'level', filter);
    return p.toString();
  }, [q, agentId, filter, mode]);
  const runs = useApi<AgentRun[]>(mode === 'runs' ? `/api/projects/${project.id}/agent-runs?${qs}` : null, { pollMs: 4000 });
  const events = useApi<AgentEvent[]>(mode === 'events' ? `/api/projects/${project.id}/agent-events?${qs}` : null, { pollMs: 4000 });
  const cur = mode === 'runs' ? runs : events;
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Agent activity</h2>
        <div className="seg" role="group" aria-label="View">
          <button className={mode === 'runs' ? 'on' : ''} onClick={() => setMode('runs')}>Runs</button>
          <button className={mode === 'events' ? 'on' : ''} onClick={() => setMode('events')}>All events</button>
        </div>
      </div>
      <p className="muted small">{mode === 'runs' ? 'One row per piece of work an agent was asked to do. Open a run for its full story: frames sampled, every model call with its prompt and answer, validation, cost and the outcome.' : 'Every step every agent took, newest first. Search covers messages, prompts, model answers, error text and episode names.'}</p>
      <div className="log-filters">
        <input type="search" value={text} onChange={(e) => setText(e.target.value)} placeholder={mode === 'runs' ? 'Search runs: episode name, error text, model…' : 'Search events: any text, e.g. “spend limit”, “validation”, an episode name…'} aria-label="Search the agent log" />
        <select value={agentId} onChange={(e) => setAgentId(e.target.value)} aria-label="Agent">
          <option value="">All agents</option>
          {agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </select>
        <select value={filter} onChange={(e) => setFilter(e.target.value)} aria-label={mode === 'runs' ? 'Status' : 'Level'}>
          {mode === 'runs' ? (
            <><option value="">Any status</option><option value="problem">Problems (failed or needs a person)</option><option value="active">In progress</option><option value="succeeded">Succeeded</option><option value="failed">Failed</option><option value="needs_human">Needs a person</option><option value="skipped">Skipped</option></>
          ) : (
            <><option value="">Any level</option><option value="problem">Warnings and errors</option><option value="error">Errors only</option></>
          )}
        </select>
      </div>
      {cur.loading && !cur.data && <Loading />}
      {cur.error && !cur.data && <ErrorState error={cur.error} onRetry={cur.reload} what="the agent log" needRole="admin" />}
      {cur.data && cur.data.length === 0 && <Empty title={q || filter || agentId ? 'Nothing matches' : 'No agent activity yet'}>{q || filter || agentId ? 'Try a different search or clear the filters.' : 'Assign episodes to an agent on a batch; its work will show up here.'}</Empty>}
      {mode === 'runs' && runs.data && runs.data.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>When</th><th>Agent</th><th>Episode</th><th>Status</th><th>Outcome / reason</th><th className="right">Calls</th><th className="right">Cost</th></tr></thead>
            <tbody>
              {runs.data.map((r) => (
                <tr key={r.id} className="clickable" onClick={() => onOpenRun(r.id)}>
                  <td className="nowrap muted" title={fmtDate(r.created_at)}>{fmtAgo(r.created_at)}</td>
                  <td>{r.agent.name}<div className="muted small">{r.role}</div></td>
                  <td>{r.episode ? r.episode.name : <span className="muted">connection test</span>}</td>
                  <td><RunStatus status={r.status} />{r.attempts > 1 && <span className="muted small"> {r.attempts} attempts</span>}</td>
                  <td className="reason">{r.error ? <><span className="mono small">{r.error_code}</span> {r.error}</> : r.summary || <span className="muted">—</span>}</td>
                  <td className="right mono">{r.model_calls}</td>
                  <td className="right mono">{usd(r.cost_usd, 4)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {mode === 'events' && events.data && events.data.length > 0 && (
        <div className="table-wrap">
          <table className="table compact">
            <thead><tr><th>When</th><th>Level</th><th>Agent</th><th>Episode</th><th>Event</th><th>What happened</th></tr></thead>
            <tbody>
              {events.data.map((e) => (
                <tr key={e.seq} className={e.run_id ? 'clickable' : ''} onClick={() => e.run_id && onOpenRun(e.run_id)}>
                  <td className="nowrap muted" title={fmtDate(e.at)}>{fmtAgo(e.at)}</td>
                  <td><Chip tone={e.level === 'error' ? 'red' : e.level === 'warning' ? 'amber' : 'slate'}>{e.level}</Chip></td>
                  <td>{e.agent.name}</td>
                  <td>{e.episode?.name || <span className="muted">—</span>}</td>
                  <td className="mono small">{e.kind}</td>
                  <td className="reason">{e.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {cur.data && cur.data.length >= (mode === 'runs' ? 100 : 200) && <p className="muted small">Showing the newest {cur.data.length}. Narrow the search to see older entries.</p>}
    </section>
  );
}

function RunDetail({ runId, onClose, onRetried }: { runId: string; onClose: () => void; onRetried: (id: string) => void }) {
  const run = useApi<AgentRun>(`/api/agent-runs/${runId}`, { pollMs: 2500, pollWhile: (d) => ACTIVE.has(d.status) });
  const retry = useAction(async () => {
    const r = await post<{ run_id: string }>(`/api/agent-runs/${runId}/retry`);
    onRetried(r.run_id);
  });
  const r = run.data;
  const problem = r && (r.status === 'failed' || r.status === 'needs_human');
  return (
    <Modal wide title={r ? `${r.agent.name}: ${r.episode?.name || 'connection test'}` : 'Agent run'} onClose={onClose}
      footer={<>{problem && r?.episode && <button className="btn" onClick={() => retry.run()} disabled={retry.busy}>{retry.busy ? 'Queuing…' : 'Retry this work'}</button>}<button className="btn primary" onClick={onClose}>Close</button></>}>
      {run.loading && !r && <Loading />}
      {run.error && !r && <ErrorNote error={run.error} />}
      {r && (
        <>
          <p>
            <RunStatus status={r.status} /> <span className="muted">{r.role} · {r.model} · {r.model_calls} model call(s) · {r.input_tokens.toLocaleString()} in / {r.output_tokens.toLocaleString()} out tokens · {usd(r.cost_usd, 4)} · {r.attempts} attempt(s) · started {fmtDate(r.started_at || r.created_at)}</span>
          </p>
          {r.error && <div className="note note-error reason" role="alert"><strong>{r.status === 'needs_human' ? 'Handed over to a person' : 'Why it failed'}</strong> <span className="mono small">{r.error_code}</span><div>{r.error}</div></div>}
          {!r.error && r.summary && <p className="note note-ok">{r.summary}</p>}
          {r.episode && <p className="small"><Link href={`/episodes/${r.episode.id}`}>Open the episode</Link> (now <span className="mono">{r.episode.state}</span>) · <Link href={`/batches/${r.episode.batch_id}`}>its batch</Link></p>}
          <ErrorNote error={retry.error} />
          <h3>What happened, step by step</h3>
          <ol className="timeline">
            {(r.events || []).map((e) => (
              <li key={e.seq} className={`lv-${e.level}`}>
                <span className="when">{new Date(e.at).toLocaleTimeString()}</span><span className="mono small">{e.kind}</span>
                <div className="reason">{e.message}</div>
                {e.data && Object.keys(e.data).length > 0 && (
                  <details><summary>details</summary><pre className="code">{JSON.stringify(e.data, null, 2)}</pre></details>
                )}
              </li>
            ))}
          </ol>
          {ACTIVE.has(r.status) && <p className="muted small"><span className="spinner small" /> still running; this view updates by itself.</p>}
        </>
      )}
    </Modal>
  );
}
