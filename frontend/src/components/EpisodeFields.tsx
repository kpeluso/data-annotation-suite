'use client';
import type { LabelValue, SchemaField } from '@/lib/types';

/** Form generated from `schema.episode_fields`. */
export function EpisodeFieldsForm({ fields, values, onChange, readOnly, issuesByField, focusKey }: {
  fields: SchemaField[]; values: Record<string, LabelValue>; onChange: (key: string, v: LabelValue) => void; readOnly?: boolean;
  issuesByField?: Record<string, string[]>; focusKey?: string | null;
}) {
  if (!fields.length) return <p className="muted">This task has no episode-level fields.</p>;
  return (
    <div className="fields-form">
      {fields.map((f) => {
        const v = values[f.key];
        const errs = issuesByField?.[f.key];
        const id = `ef-${f.key}`;
        return (
          <div key={f.key} className={`field${errs ? ' has-issue' : ''}${focusKey === f.key ? ' flash' : ''}`} data-field={f.key}>
            <span className="field-label" id={`${id}-l`}>
              {f.label || f.key}
              {f.required && <span className="req" title="required"> *</span>}
            </span>
            {f.type === 'enum' && (f.options || []).length <= 5 && (
              <div className="seg" role="radiogroup" aria-labelledby={`${id}-l`}>
                {(f.options || []).map((o) => (
                  <button key={o} type="button" role="radio" aria-checked={v === o} className={v === o ? 'on' : ''} disabled={readOnly} onClick={() => onChange(f.key, v === o && !f.required ? null : o)}>
                    {o}
                  </button>
                ))}
              </div>
            )}
            {f.type === 'enum' && (f.options || []).length > 5 && (
              <select aria-labelledby={`${id}-l`} value={typeof v === 'string' ? v : ''} disabled={readOnly} onChange={(e) => onChange(f.key, e.target.value || null)}>
                <option value="">— choose —</option>
                {(f.options || []).map((o) => <option key={o} value={o}>{o}</option>)}
              </select>
            )}
            {f.type === 'bool' && (
              <div className="seg" role="radiogroup" aria-labelledby={`${id}-l`}>
                <button type="button" role="radio" aria-checked={v === true} className={v === true ? 'on' : ''} disabled={readOnly} onClick={() => onChange(f.key, true)}>Yes</button>
                <button type="button" role="radio" aria-checked={v === false} className={v === false ? 'on' : ''} disabled={readOnly} onClick={() => onChange(f.key, false)}>No</button>
              </div>
            )}
            {f.type === 'number' && (
              <input type="number" aria-labelledby={`${id}-l`} value={typeof v === 'number' ? v : ''} disabled={readOnly} onChange={(e) => onChange(f.key, e.target.value === '' ? null : Number(e.target.value))} />
            )}
            {f.type === 'text' && (
              <textarea aria-labelledby={`${id}-l`} rows={3} value={typeof v === 'string' ? v : ''} disabled={readOnly} onChange={(e) => onChange(f.key, e.target.value)} />
            )}
            {errs?.map((m, i) => <span key={i} className="field-hint err">{m}</span>)}
          </div>
        );
      })}
    </div>
  );
}

export function showValue(v: LabelValue): string {
  if (v === true) return 'Yes';
  if (v === false) return 'No';
  if (v == null || v === '') return '—';
  return String(v);
}

/** Read-only key/value list of episode labels, optionally next to a second column for comparison. */
export function EpisodeFieldsView({ fields, values, other, otherTitle, title, diffKeys, onPick }: {
  fields: SchemaField[]; values: Record<string, LabelValue>; title?: string; other?: Record<string, LabelValue>; otherTitle?: string;
  diffKeys?: Set<string>; onPick?: (key: string) => void;
}) {
  return (
    <table className="table compact kv">
      {(title || other) && (
        <thead>
          <tr>
            <th>Field</th>
            <th>{title || 'Value'}</th>
            {other && <th>{otherTitle}</th>}
            {onPick && <th />}
          </tr>
        </thead>
      )}
      <tbody>
        {fields.map((f) => (
          <tr key={f.key} className={diffKeys?.has(f.key) ? 'diff' : ''}>
            <th scope="row">{f.label || f.key}</th>
            <td>{showValue(values[f.key])}</td>
            {other && <td>{showValue(other[f.key])}</td>}
            {onPick && <td className="right"><button className="btn small" onClick={() => onPick(f.key)}>Add finding</button></td>}
          </tr>
        ))}
        {!fields.length && <tr><td className="muted">No episode-level fields.</td></tr>}
      </tbody>
    </table>
  );
}
