'use client';
import { useState } from 'react';
import Link from 'next/link';
import { get, post } from '@/lib/api';
import { useAction } from '@/lib/useApi';
import type { Check, Dashboard, Metrics, QaEpisodeRow, QaResult, User, VerifyResult } from '@/lib/types';
import { fmtDate, fmtMetric, fmtPct, humanize, short } from '@/lib/format';
import { Chip, Confirm, Empty, ErrorNote, Field, Modal, Stat, StateBar, StateChip, StateCounts } from './ui';

const KEY_METRICS = ['episode_pass_rate', 'schema_completeness', 'first_pass_rate', 'human_review_coverage', 'residual_critical_defect_rate', 'residual_major_defect_rate', 'indeterminate_rate'];
const PROCESS_METRICS = ['found_critical_defect_rate', 'found_major_defect_rate', 'found_minor_defect_rate', 'adjudication_rate', 'rework_rate', 'reviewer_agreement_rate', 'reviewer_disagreement_rate', 'median_annotation_seconds', 'median_review_seconds', 'median_cycle_seconds'];

export const AGREEMENT_NOTE = 'Agreement is not proof of correctness: two people can agree and both be wrong. Agreement is reported next to defect and adjudication metrics and is not an acceptance threshold by default.';

function ChecksTable({ checks, other, otherTitle }: { checks: Check[]; other?: Check[]; otherTitle?: string }) {
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr><th>Check</th><th>Threshold</th><th className="right">Value</th>{other && <th className="right">{otherTitle}</th>}<th>Result</th><th>If it fails</th></tr>
        </thead>
        <tbody>
          {checks.map((c) => {
            const o = other?.find((x) => x.metric === c.metric);
            return (
              <tr key={c.metric}>
                <th scope="row">{humanize(c.metric)}</th>
                <td className="mono">{c.op} {fmtMetric(c.metric, c.threshold)}</td>
                <td className="right mono">{fmtMetric(c.metric, c.value)}</td>
                {other && <td className={`right mono${o && o.value !== c.value ? ' changed' : ''}`}>{o ? fmtMetric(o.metric, o.value) : '–'}</td>}
                <td>{c.passed ? <Chip tone="green">✓ pass</Chip> : <Chip tone="red">✕ fail</Chip>}{c.note && <span className="muted small"> {c.note}</span>}</td>
                <td><StateChip state={c.on_fail} /></td>
              </tr>
            );
          })}
          {!checks.length && <tr><td colSpan={6} className="muted">The policy defines no thresholds.</td></tr>}
        </tbody>
      </table>
    </div>
  );
}

function MetricGrid({ m, names }: { m: Metrics; names: string[] }) {
  return (
    <div className="stats">
      {names.filter((n) => n in m).map((n) => <Stat key={n} label={humanize(n)} value={fmtMetric(n, m[n])} />)}
    </div>
  );
}

function BreakdownTable({ title, rows, nameOf, note }: { title: string; rows: Record<string, Record<string, number | null>> | undefined; nameOf: (k: string) => string; note?: string }) {
  const keys = Object.keys(rows || {});
  if (!rows || !keys.length) return <div><h3>{title}</h3><p className="muted small">No data yet.</p></div>;
  const cols = Object.keys(rows[keys[0]]);
  return (
    <div>
      <h3>{title}</h3>
      <div className="table-wrap">
        <table className="table compact">
          <thead><tr><th>{title.replace(/^Per /, '')}</th>{cols.map((c) => <th key={c} className="right">{humanize(c)}</th>)}</tr></thead>
          <tbody>
            {keys.map((k) => (
              <tr key={k}>
                <th scope="row">{nameOf(k)}</th>
                {cols.map((c) => <td key={c} className="right mono">{fmtMetric(c, rows[k][c])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {note && <p className="fine">{note}</p>}
    </div>
  );
}

function Strata({ m }: { m: Metrics }) {
  const s = (m.strata || {}) as Record<string, unknown>;
  const groups = [['defects_by_category', 'Confirmed defects by category'], ['defects_by_annotation_class', 'By annotation class'], ['defects_by_camera', 'By camera']] as const;
  return (
    <div className="grid3">
      {groups.map(([k, title]) => {
        const d = (s[k] || {}) as Record<string, number>;
        const entries = Object.entries(d).sort((a, b) => b[1] - a[1]);
        const max = Math.max(1, ...entries.map(([, n]) => n));
        return (
          <div key={k}>
            <h3>{title}</h3>
            {entries.length === 0 ? <p className="muted small">None.</p> : (
              <table className="table compact bars">
                <tbody>
                  {entries.map(([name, n]) => (
                    <tr key={name} title={`${name}: ${n}`}>
                      <th scope="row">{name}</th>
                      <td className="bar-cell"><span className="hbar" style={{ width: `${(n / max) * 100}%` }} /></td>
                      <td className="right mono">{n}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        );
      })}
    </div>
  );
}

function EpisodeDrill({ rows }: { rows: QaEpisodeRow[] }) {
  if (!rows.length) return <p className="muted">No episodes.</p>;
  return (
    <div className="table-wrap">
      <table className="table compact">
        <thead><tr><th>Episode</th><th>State</th><th>Gate</th><th className="right">Completeness</th><th className="right">Rework</th><th>Adjudicated</th><th>Confirmed defects (found in review)</th><th>Residual issues (in approved revision)</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.episode_id}>
              <td><Link href={`/episodes/${r.episode_id}`}>{r.name}</Link></td>
              <td><StateChip state={r.state} /></td>
              <td>{r.passed ? <Chip tone="green">✓ pass</Chip> : r.revision_id ? <Chip tone="red">✕ fail</Chip> : <Chip tone="gray">not approved</Chip>}</td>
              <td className="right mono">{fmtPct(r.completeness, 0)}</td>
              <td className="right mono">{r.rework_count}</td>
              <td>{r.adjudicated ? 'yes' : '–'}</td>
              <td>{r.confirmed_defects.length ? <span className="chip-row">{r.confirmed_defects.map((d, i) => <StateChip key={i} state={d.severity} title={d.category} />)}<span className="muted small"> {r.confirmed_defects.map((d) => d.category).join(', ')}</span></span> : '–'}</td>
              <td>{r.residual_issues.length ? <ul className="plain">{r.residual_issues.map((i, k) => <li key={k} title={i.code}>{i.message}</li>)}</ul> : '–'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Outcome({ o }: { o: string | null | undefined }) {
  return o ? <StateChip state={o} /> : <Chip tone="gray">–</Chip>;
}

/** Read-only summary of one recorded result (also the whole customer view). */
export function ResultSummary({ r, internal }: { r: QaResult; internal: boolean }) {
  return (
    <div>
      <div className="result-head">
        <div>Outcome <Outcome o={r.outcome} /></div>
        <div className="muted">Gate recommended <Outcome o={r.recommended_outcome} />{r.is_override && <Chip tone="amber">override</Chip>}</div>
        <div className="muted small">Decided {fmtDate(r.decided_at)}{internal && r.decided_by ? ` by ${r.decided_by.display_name || r.decided_by.email}` : ''} · evaluated as of {fmtDate(r.as_of)}</div>
      </div>
      {r.decision_rationale && <blockquote className="quote">{r.decision_rationale}</blockquote>}
      <MetricGrid m={r.metrics} names={['episodes_total', 'episodes_approved', 'episodes_passed', 'episodes_indeterminate', ...KEY_METRICS]} />
      <h3>Policy checks</h3>
      <ChecksTable checks={r.checks} />
      <h3>Process metrics</h3>
      <MetricGrid m={r.metrics} names={PROCESS_METRICS} />
      <Strata m={r.metrics} />
      <p className="note note-info">{AGREEMENT_NOTE}</p>
      <p className="fine mono">result {short(r.id)} · inputs sha256 {short(r.inputs_sha256, 16)}… · policy version {short(r.policy_version_id)}</p>
    </div>
  );
}

function VerifyButton({ resultId }: { resultId: string }) {
  const [res, setRes] = useState<VerifyResult | null>(null);
  const v = useAction(async () => setRes(await get<VerifyResult>(`/api/qa/results/${resultId}/verify`)));
  return (
    <span className="verify">
      <button className="btn small" onClick={() => v.run()} disabled={v.busy}>{v.busy ? 'Recomputing…' : 'Verify reproducibility'}</button>
      {res && (res.reproduced ? (
        <Chip tone="green" title="Recomputed from the recorded inputs: identical metrics, outcome and input hash">✓ reproduced</Chip>
      ) : (
        <Chip tone="red" title={`Differences: ${res.metric_differences.join(', ') || 'none'}; recomputed outcome ${res.recomputed_outcome}; input hash ${res.inputs_sha256_matches ? 'matches' : 'differs'}`}>
          ✕ not reproduced{res.metric_differences.length ? `: ${res.metric_differences.join(', ')}` : ''}{!res.inputs_sha256_matches ? ' (inputs changed)' : ''}
        </Chip>
      ))}
      {v.error && <span className="err small">{v.error.message}</span>}
    </span>
  );
}

function DecideDialog({ batchId, result, onClose, onDecided }: { batchId: string; result: QaResult; onClose: () => void; onDecided: () => void }) {
  const [outcome, setOutcome] = useState<string>(result.recommended_outcome);
  const [rationale, setRationale] = useState('');
  const eps = result.episodes || [];
  const reworkable = eps.filter((e) => e.state === 'batch_qa');
  const [picked, setPicked] = useState<Set<string>>(() => new Set(reworkable.filter((e) => !e.passed).map((e) => e.episode_id)));
  const override = outcome !== result.recommended_outcome;
  const rationaleOk = !override || rationale.trim().length >= 10;
  const decide = useAction(async () => {
    await post(`/api/batches/${batchId}/qa/decide`, { outcome, rationale: rationale.trim() || null, rework_episode_ids: outcome === 'rework' ? [...picked] : [] });
    onDecided(); // closes only after the server recorded the decision
  });
  const toggle = (id: string) => setPicked((s) => {
    const n = new Set(s);
    if (n.has(id)) n.delete(id);
    else n.add(id);
    return n;
  });
  return (
    <Modal
      wide
      title="Batch decision"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={decide.busy}>Cancel</button>
          <button className={`btn ${outcome === 'accept' ? 'primary' : 'danger'}`} disabled={decide.busy || !rationaleOk || (outcome === 'rework' && picked.size === 0)} onClick={() => decide.run()}>
            {decide.busy ? 'Recording…' : `Record decision: ${outcome}`}
          </button>
        </>
      }
    >
      <p>The quality gate recommends <Outcome o={result.recommended_outcome} />. The decision is explicit, final for this result and written to the audit trail with your name.</p>
      <div className="seg big" role="radiogroup" aria-label="Outcome">
        {(['accept', 'rework', 'reject'] as const).map((o) => (
          <button key={o} type="button" role="radio" aria-checked={outcome === o} className={outcome === o ? `on v-${o === 'accept' ? 'approve' : o === 'reject' ? 'reject' : 'uncertain'}` : ''} onClick={() => setOutcome(o)}>
            {humanize(o)}{o === result.recommended_outcome ? ' (recommended)' : ''}
          </button>
        ))}
      </div>
      <p className="muted small">
        {outcome === 'accept' && 'All episodes in the gate become accepted and can be exported and shared.'}
        {outcome === 'reject' && 'All episodes in the gate are rejected. This cannot be undone.'}
        {outcome === 'rework' && 'The ticked episodes lose their approval and go back to their annotators; the others keep their approval. The batch returns to rework.'}
      </p>
      {override && <p className="note note-warn">You are overriding the gate’s recommendation. A rationale of at least 10 characters is required.</p>}
      <Field label={override ? 'Rationale (required for an override)' : 'Rationale (optional)'} required={override}>
        <textarea rows={3} value={rationale} onChange={(e) => setRationale(e.target.value)} />
      </Field>
      {outcome === 'rework' && (
        <fieldset className="finding-form">
          <legend>Episodes to send back ({picked.size} of {reworkable.length})</legend>
          {reworkable.length === 0 && <p className="muted">No episodes are in the gate.</p>}
          <ul className="check-list">
            {reworkable.map((e) => (
              <li key={e.episode_id}>
                <label className="check">
                  <input type="checkbox" checked={picked.has(e.episode_id)} onChange={() => toggle(e.episode_id)} />
                  <span className="grow">{e.name}</span>
                  {e.passed ? <Chip tone="green">✓ pass</Chip> : <Chip tone="red">✕ fail</Chip>}
                  {e.residual_issues.length > 0 && <span className="muted small">{e.residual_issues.length} residual issue(s)</span>}
                </label>
              </li>
            ))}
          </ul>
        </fieldset>
      )}
      <ErrorNote error={decide.error} />
    </Modal>
  );
}

export default function QADashboard({ dash, members, onChanged }: { dash: Dashboard; members?: User[]; onChanged: () => void }) {
  const internal = !!dash.live;
  const [deciding, setDeciding] = useState(false);
  const [confirmRun, setConfirmRun] = useState(false);
  const [confirmWithdraw, setConfirmWithdraw] = useState(false);
  const [openResult, setOpenResult] = useState<QaResult | null>(null);
  const [waiting, setWaiting] = useState(false);
  const b = dash.batch;
  const run = useAction(async () => {
    await post(`/api/batches/${b.id}/qa/run`);
    setConfirmRun(false);
    setWaiting(true); // 202: the result appears as `pending_result` once the workflow has computed it
    onChanged();
  });
  const withdraw = useAction(async () => {
    await post(`/api/batches/${b.id}/qa/withdraw`);
    setConfirmWithdraw(false);
    onChanged();
  });

  if (!internal) {
    return dash.result ? <ResultSummary r={dash.result} internal={false} /> : <Empty title="No decided quality result yet">This batch has been shared with you, but its quality gate has not been decided.</Empty>;
  }
  const live = dash.live!;
  const pending = dash.pending_result || null;
  if (pending && waiting) setWaiting(false);
  const hard = (dash.blockers || []).filter((x) => x.severity !== 'warning');
  const nameOf = (id: string) => {
    const u = members?.find((m) => m.id === id);
    return u ? u.display_name || u.email : id === 'None' ? 'unassigned' : short(id);
  };
  const canRun = ['open', 'rework', 'batch_qa'].includes(b.status);

  return (
    <div className="qa">
      <p className="note note-info" role="note"><strong>Agreement is not proof of correctness.</strong> Two people can agree and both be wrong; read agreement next to defect and adjudication metrics.</p>

      <section className="panel">
        <div className="panel-head">
          <h2>Progress</h2>
          <span>Batch <StateChip state={b.status} /></span>
        </div>
        <StateBar counts={b.episode_counts || {}} />
        <div className="under"><StateCounts counts={b.episode_counts} /></div>
        <h3>Blockers</h3>
        {(dash.blockers || []).length === 0 ? <p className="note note-ok">Nothing blocks the quality gate.</p> : (
          <ul className="blockers">
            {dash.blockers!.map((x, i) => (
              <li key={i}><Chip tone={x.severity === 'warning' ? 'amber' : 'red'}>{x.severity === 'warning' ? 'warning' : 'blocker'}</Chip> {x.message}</li>
            ))}
          </ul>
        )}
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>Quality gate</h2>
          <div className="page-actions">
            {b.status === 'batch_qa' && <button className="btn" onClick={() => setConfirmWithdraw(true)} disabled={withdraw.busy}>Withdraw from gate</button>}
            <button className="btn primary" onClick={() => setConfirmRun(true)} disabled={!canRun || hard.length > 0 || run.busy || waiting} title={hard.length ? 'Resolve the blockers first' : !canRun ? `The batch is ${b.status}` : undefined}>
              {waiting ? 'Computing…' : pending ? 'Re-run quality gate' : 'Run quality gate'}
            </button>
          </div>
        </div>
        <ErrorNote error={run.error || withdraw.error} />
        <p className="muted small">
          Policy: <strong>{dash.policy?.name}</strong>{dash.policy?.version != null && ` · version ${dash.policy.version}`}. {dash.policy?.definition.note}
        </p>
        {pending ? (
          <>
            <div className="result-head">
              <div>Recorded result awaiting a decision · recommends <Outcome o={pending.recommended_outcome} /></div>
              <div className="muted small">computed {fmtDate(pending.created_at)} · as of {fmtDate(pending.as_of)} · inputs {short(pending.inputs_sha256, 12)}…</div>
              <div className="page-actions">
                <VerifyButton resultId={pending.id} />
                <button className="btn primary" onClick={() => setDeciding(true)}>Accept / Rework / Reject…</button>
              </div>
            </div>
            <ChecksTable checks={pending.checks} other={live.checks} otherTitle="Live now" />
            <p className="fine">“Value” is the recorded, reproducible result the decision applies to. “Live now” is recomputed on every load and is highlighted where it has drifted since.</p>
          </>
        ) : (
          <>
            <div className="result-head">
              <div>Live preview · would recommend <Outcome o={live.would_recommend} /></div>
              <div className="muted small">{live.note}</div>
            </div>
            <ChecksTable checks={live.checks} />
          </>
        )}
      </section>

      <section className="panel">
        <h2>Metrics <span className="muted small">{pending ? 'recorded result' : 'live preview'}</span></h2>
        <MetricGrid m={(pending || live).metrics} names={['episodes_total', 'episodes_approved', 'episodes_passed', 'episodes_indeterminate', 'episodes_ingest_failed', ...KEY_METRICS]} />
        <h3>Process</h3>
        <MetricGrid m={(pending || live).metrics} names={PROCESS_METRICS} />
        <Strata m={(pending || live).metrics} />
      </section>

      <section className="panel">
        <h2>Episodes <span className="muted small">{pending ? 'as recorded' : 'live'}</span></h2>
        <EpisodeDrill rows={pending?.episodes || live.episodes} />
      </section>

      <section className="panel">
        <h2>People and models</h2>
        <div className="grid2">
          <BreakdownTable title="Per annotator" rows={(pending || live).metrics.per_annotator} nameOf={nameOf} />
          <BreakdownTable title="Per reviewer" rows={(pending || live).metrics.per_reviewer} nameOf={nameOf} note="“Upheld / overturned” come from adjudication and rework outcomes. Blind agreement compares the reviewer’s independent pass with the annotation." />
        </div>
        <BreakdownTable title="Per model" rows={(pending || live).metrics.per_model} nameOf={(k) => k} note="Precision/recall treat “verdict = reject” as positive and use human review / adjudication outcomes as ground truth; n/a where no ground truth exists." />
      </section>

      <section className="panel">
        <h2>Result history</h2>
        {(dash.history || []).length === 0 ? <p className="muted">No decided or superseded results yet.</p> : (
          <div className="table-wrap">
            <table className="table compact">
              <thead><tr><th>Computed</th><th>Status</th><th>Recommended</th><th>Outcome</th><th>Decided by</th><th>Rationale</th><th /></tr></thead>
              <tbody>
                {dash.history!.map((r) => (
                  <tr key={r.id}>
                    <td className="nowrap">{fmtDate(r.created_at)}</td>
                    <td><StateChip state={r.status} /></td>
                    <td><Outcome o={r.recommended_outcome} /></td>
                    <td><Outcome o={r.outcome} />{r.is_override && <Chip tone="amber">override</Chip>}</td>
                    <td>{r.decided_by ? r.decided_by.display_name || r.decided_by.email : '–'}</td>
                    <td>{r.decision_rationale || '–'}</td>
                    <td className="right nowrap"><button className="btn small" onClick={() => setOpenResult(r)}>Details</button> <VerifyButton resultId={r.id} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {confirmRun && (
        <Confirm title="Run the quality gate?" confirmLabel="Run quality gate" busy={run.busy} error={run.error} onConfirm={() => run.run()} onClose={() => setConfirmRun(false)}>
          <p>The batch moves to <StateChip state="batch_qa" /> and approved episodes are frozen into the gate. A reproducible result is recorded against the current policy version; any earlier undecided result is superseded. Nothing is accepted until you decide.</p>
        </Confirm>
      )}
      {confirmWithdraw && (
        <Confirm title="Withdraw the batch from the gate?" confirmLabel="Withdraw" danger busy={withdraw.busy} error={withdraw.error} onConfirm={() => withdraw.run()} onClose={() => setConfirmWithdraw(false)}>
          <p>The undecided result is superseded, episodes return to “approved” and the batch reopens.</p>
        </Confirm>
      )}
      {deciding && pending && (
        <DecideDialog batchId={b.id} result={pending} onClose={() => setDeciding(false)} onDecided={() => { setDeciding(false); onChanged(); }} />
      )}
      {openResult && (
        <Modal wide title={`Quality result · ${fmtDate(openResult.created_at)}`} onClose={() => setOpenResult(null)}>
          <ResultSummary r={openResult} internal />
        </Modal>
      )}
    </div>
  );
}
