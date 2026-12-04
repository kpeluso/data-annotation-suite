'use client';
import type { Comparison, LabelDiff, SchemaField, SegmentDiff } from '@/lib/types';
import { fmtPct, fmtTime } from '@/lib/format';
import { showValue } from './EpisodeFields';
import { Chip } from './ui';

const KIND: Record<string, { label: string; tone: string }> = {
  label: { label: 'different label', tone: 'red' },
  boundary: { label: 'boundary mismatch', tone: 'amber' },
  only_annotator: { label: 'only annotator', tone: 'blue' },
  only_reviewer: { label: 'only reviewer', tone: 'purple' },
};

/** Annotator vs reviewer differences. Click a row to seek / select. */
export function DiffList({ labelDiffs, segmentDiffs, fields, onSegment, onField, summary }: {
  labelDiffs: LabelDiff[]; segmentDiffs: SegmentDiff[]; fields: SchemaField[]; onSegment?: (d: SegmentDiff) => void; onField?: (d: LabelDiff) => void;
  summary?: Pick<Comparison, 'labels_compared' | 'label_agreement' | 'mean_segment_iou'>;
}) {
  const none = !labelDiffs.length && !segmentDiffs.length;
  return (
    <div className="diffs">
      {summary && (
        <p className="muted small">
          {summary.labels_compared} field(s) compared · label agreement {fmtPct(summary.label_agreement, 0)} · mean segment IoU {summary.mean_segment_iou == null ? 'n/a' : summary.mean_segment_iou.toFixed(2)}
        </p>
      )}
      {none && <p className="note note-ok">No differences between the annotation and the independent pass on the compared fields and tracks.</p>}
      {labelDiffs.length > 0 && (
        <table className="table compact">
          <thead><tr><th>Field</th><th>Annotator</th><th>Reviewer</th></tr></thead>
          <tbody>
            {labelDiffs.map((d) => (
              <tr key={d.field} className={`diff${onField ? ' clickable' : ''}`} onClick={() => onField?.(d)}>
                <th scope="row">{fields.find((f) => f.key === d.field)?.label || d.field}</th>
                <td>{showValue(d.annotator)}</td>
                <td>{showValue(d.reviewer)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {segmentDiffs.length > 0 && (
        <ul className="diff-list">
          {segmentDiffs.map((d, i) => (
            <li key={i}>
              <button type="button" onClick={() => onSegment?.(d)} disabled={!onSegment}>
                <Chip tone={KIND[d.kind]?.tone || 'gray'}>{KIND[d.kind]?.label || d.kind}</Chip>
                <span className="grow">
                  <span className="muted">{d.track}:</span>{' '}
                  {d.kind === 'only_reviewer' ? <>— vs <strong>{d.reviewer_label || '?'}</strong></> : d.kind === 'only_annotator' ? <><strong>{d.annotator_label || '?'}</strong> vs —</> : <><strong>{d.annotator_label || '?'}</strong> vs <strong>{d.reviewer_label || '?'}</strong></>}
                  {d.iou != null && <span className="muted mono"> IoU {d.iou.toFixed(2)}</span>}
                </span>
                <span className="mono muted">{fmtTime(d.start)}–{fmtTime(d.end)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      <p className="fine">Agreement is not proof of correctness: two people can agree and both be wrong.</p>
    </div>
  );
}
