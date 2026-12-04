'use client';
import { ReactNode, useEffect, useId, useRef } from 'react';
import type { ApiError } from '@/lib/api';
import type { Issue } from '@/lib/types';
import { fmtTime, humanize } from '@/lib/format';

// ---- workflow state chips: one colour per state, used everywhere
const STATE_TONE: Record<string, string> = {
  ingested: 'slate', validating: 'slate', ingest_failed: 'red', ready: 'sky', assigned: 'indigo', annotating: 'blue',
  submitted: 'violet', independent_review: 'purple', rework: 'orange', adjudication: 'amber', episode_approved: 'teal',
  batch_qa: 'cyan', accepted: 'green', rejected: 'red', exported: 'emerald', indeterminate: 'gray',
  // batch
  open: 'sky',
  // outcomes, verdicts, misc
  accept: 'green', approve: 'green', reject: 'red', uncertain: 'amber', pending: 'slate', running: 'blue', done: 'green', failed: 'red',
  queued: 'slate', computed: 'cyan', decided: 'green', superseded: 'gray', revoked: 'gray', expired: 'gray',
  critical: 'red', major: 'orange', minor: 'amber', info: 'slate', error: 'red', warning: 'amber',
  flag: 'amber', correction: 'violet', draft: 'slate', active: 'blue', resolved: 'green', blind_submitted: 'purple',
};
const STATE_LABEL: Record<string, string> = {
  independent_review: 'In review', episode_approved: 'Approved', batch_qa: 'Batch QA', ingest_failed: 'Ingest failed', rework: 'Rework',
};
export function StateChip({ state, title }: { state: string | null | undefined; title?: string }) {
  if (!state) return <span className="chip tone-gray">–</span>;
  return (
    <span className={`chip tone-${STATE_TONE[state] || 'gray'}`} title={title || state}>
      {STATE_LABEL[state] || humanize(state)}
    </span>
  );
}
export function Chip({ tone = 'gray', children, title }: { tone?: string; children: ReactNode; title?: string }) {
  return <span className={`chip tone-${tone}`} title={title}>{children}</span>;
}
export function BoolChip({ ok, yes = 'Yes', no = 'No' }: { ok: boolean; yes?: string; no?: string }) {
  return <span className={`chip tone-${ok ? 'green' : 'gray'}`}>{ok ? yes : no}</span>;
}

// ---- page states
export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className="state-box" role="status" aria-live="polite">
      <span className="spinner" aria-hidden /> {label}
    </div>
  );
}
export function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="state-box empty">
      <strong>{title}</strong>
      {children && <p>{children}</p>}
      {action}
    </div>
  );
}
/** Error state for a failed page/section load. 403 and 404 get specific explanations. */
export function ErrorState({ error, onRetry, what = 'this page', needRole }: { error: ApiError; onRetry?: () => void; what?: string; needRole?: string }) {
  let title = `Could not load ${what}`;
  let hint: ReactNode = null;
  if (error.status === 403) {
    title = 'Permission denied';
    hint = needRole ? `This requires the ${needRole} role on the project. Ask a project admin to grant it.` : 'Your role on this project does not allow this. Ask a project admin for access.';
  } else if (error.status === 404) {
    title = 'Not found';
    hint = 'It does not exist, or it has not been shared with you.';
  } else if (error.status === 401) {
    title = 'Signed out';
    hint = 'Your session has expired. Redirecting to sign in…';
  }
  return (
    <div className="state-box error" role="alert">
      <strong>{title}</strong>
      <p>{error.message}</p>
      {hint && <p className="muted">{hint}</p>}
      {onRetry && error.status !== 403 && error.status !== 404 && (
        <button className="btn" onClick={onRetry}>Retry</button>
      )}
    </div>
  );
}
/** Inline error for a failed action, with server-provided details. */
export function ErrorNote({ error, onIssue }: { error: ApiError | null | undefined; onIssue?: (i: Issue) => void }) {
  if (!error) return null;
  return (
    <div className="note note-error" role="alert">
      <div>{error.message}</div>
      {error.lines.length > 0 && <ul>{error.lines.map((l, i) => <li key={i}>{l}</li>)}</ul>}
      {error.issues.length > 0 && <IssueList issues={error.issues} onPick={onIssue} />}
    </div>
  );
}
export function IssueList({ issues, onPick }: { issues: Issue[]; onPick?: (i: Issue) => void }) {
  if (!issues.length) return null;
  const sorted = [...issues].sort((a, b) => (a.severity === b.severity ? 0 : a.severity === 'error' ? -1 : 1));
  return (
    <ul className="issue-list">
      {sorted.map((i, k) => (
        <li key={k}>
          <button type="button" className="issue" onClick={() => onPick?.(i)} disabled={!onPick} title={i.code}>
            <span className={`dot tone-${i.severity === 'error' ? 'red' : 'amber'}`} aria-hidden />
            <span className="issue-msg">{i.message}</span>
            {i.start != null && <span className="mono muted">{fmtTime(i.start)}</span>}
          </button>
        </li>
      ))}
    </ul>
  );
}

// ---- modal (native <dialog>: focus trap + Esc for free)
export function Modal({ title, onClose, children, footer, wide }: { title: string; onClose: () => void; children: ReactNode; footer?: ReactNode; wide?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
  }, []);
  return (
    <dialog
      ref={ref}
      className={`modal${wide ? ' wide' : ''}`}
      aria-labelledby={id}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onKeyDown={(e) => e.stopPropagation()}
    >
      <header className="modal-head">
        <h2 id={id}>{title}</h2>
        <button className="btn ghost icon" onClick={onClose} aria-label="Close">×</button>
      </header>
      <div className="modal-body">{children}</div>
      {footer && <footer className="modal-foot">{footer}</footer>}
    </dialog>
  );
}
export function Confirm({ title, children, confirmLabel, danger, busy, error, onConfirm, onClose }: {
  title: string; children?: ReactNode; confirmLabel: string; danger?: boolean; busy?: boolean; error?: ApiError | null; onConfirm: () => void; onClose: () => void;
}) {
  return (
    <Modal
      title={title}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button className={`btn ${danger ? 'danger' : 'primary'}`} onClick={onConfirm} disabled={busy}>
            {busy ? 'Working…' : confirmLabel}
          </button>
        </>
      }
    >
      {children}
      <ErrorNote error={error} />
    </Modal>
  );
}

export interface TabDef { key: string; label: ReactNode; badge?: ReactNode; tone?: string }
export function Tabs({ tabs, value, onChange, small }: { tabs: TabDef[]; value: string; onChange: (k: string) => void; small?: boolean }) {
  return (
    <div className={`tabs${small ? ' small' : ''}`} role="tablist">
      {tabs.map((t) => (
        <button key={t.key} role="tab" aria-selected={value === t.key} className={value === t.key ? 'tab active' : 'tab'} onClick={() => onChange(t.key)}>
          {t.label}
          {t.badge != null && t.badge !== 0 && t.badge !== '' && <span className={`badge tone-${t.tone || 'gray'}`}>{t.badge}</span>}
        </button>
      ))}
    </div>
  );
}

export function Field({ label, hint, children, required }: { label: ReactNode; hint?: ReactNode; children: ReactNode; required?: boolean }) {
  return (
    <label className="field">
      <span className="field-label">
        {label}
        {required && <span className="req" title="required"> *</span>}
      </span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}
export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd">{children}</kbd>;
}
export function PageHeader({ title, crumbs, actions, sub }: { title: ReactNode; crumbs?: ReactNode; actions?: ReactNode; sub?: ReactNode }) {
  return (
    <header className="page-head">
      <div>
        {crumbs && <nav className="crumbs" aria-label="Breadcrumb">{crumbs}</nav>}
        <h1>{title}</h1>
        {sub && <div className="page-sub">{sub}</div>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}
export function Stat({ label, value, tone, hint }: { label: string; value: ReactNode; tone?: string; hint?: string }) {
  return (
    <div className={`stat${tone ? ` tone-${tone}` : ''}`} title={hint}>
      <div className="stat-value">{value}</div>
      <div className="stat-label">{label}</div>
    </div>
  );
}
/** Proportional bar of counts by workflow state. */
export function StateBar({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0);
  const total = entries.reduce((a, [, n]) => a + n, 0);
  if (!total) return <div className="statebar empty" aria-label="no episodes" />;
  return (
    <div className="statebar" role="img" aria-label={entries.map(([s, n]) => `${n} ${s}`).join(', ')}>
      {entries.map(([s, n]) => (
        <span key={s} className={`tone-${STATE_TONE[s] || 'gray'} solid`} style={{ flexGrow: n }} title={`${humanize(s)}: ${n}`} />
      ))}
    </div>
  );
}
export function StateCounts({ counts }: { counts: Record<string, number> | undefined }) {
  const entries = Object.entries(counts || {}).filter(([, n]) => n > 0);
  if (!entries.length) return <span className="muted">no episodes</span>;
  return (
    <span className="chip-row">
      {entries.map(([s, n]) => (
        <span key={s} className={`chip tone-${STATE_TONE[s] || 'gray'}`}>{STATE_LABEL[s] || humanize(s)} · {n}</span>
      ))}
    </span>
  );
}
