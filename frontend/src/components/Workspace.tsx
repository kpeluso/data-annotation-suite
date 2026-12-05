'use client';
import { ReactNode, useEffect } from 'react';
import Link from 'next/link';
import { useApi } from '@/lib/useApi';
import type { EpisodeDetail, Finding, Review, SchemaTrack, AnnoItem, Telemetry } from '@/lib/types';
import { PlayerController, usePlayerController, usePlayerTime } from '@/lib/player';
import BBoxOverlay from './BBoxOverlay';
import { useCurrentProject } from './AppShell';
import { Chip, StateChip } from './ui';
import { fmtDate, fmtDur, fmtTime, humanize } from '@/lib/format';
import { describeItem, trackColor } from '@/lib/anno';

/** Episode + telemetry + a player controller sized to the episode. */
export function useEpisodeMedia(id: string) {
  const ep = useApi<EpisodeDetail>(`/api/episodes/${id}`);
  const tele = useApi<Telemetry[]>(`/api/episodes/${id}/telemetry`);
  useCurrentProject(ep.data?.project_id);
  const streams = ep.data?.streams || [];
  const fps = streams.find((s) => s.fps)?.fps || 30;
  const duration = ep.data?.duration_s ?? Math.max(0, ...streams.map((s) => (s.duration_s || 0) + (s.start_offset_s || 0)));
  const ctrl = usePlayerController(duration, fps);
  return { ep, telemetry: tele.data, ctrl, streams, duration };
}

export function WorkspaceHeader({ ep, mode, status, actions }: { ep: EpisodeDetail; mode: string; status?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="ws-head">
      <Link href={`/episodes/${ep.id}`} className="btn ghost small" title="Back to the episode">← Episode</Link>
      <div className="ws-title">
        <span className="ws-mode">{mode}</span>
        <strong>{ep.name}</strong>
        <StateChip state={ep.state} />
        {ep.rework_count > 0 && <Chip tone="orange">rework round {ep.rework_count}</Chip>}
        <span className="muted small">{ep.batch.name} · {fmtDur(ep.duration_s)}</span>
      </div>
      <div className="ws-status" aria-live="polite">{status}</div>
      <div className="ws-actions">{actions}</div>
    </header>
  );
}
export function TaskInstruction({ text }: { text: string | undefined | null }) {
  if (!text) return null;
  return (
    <div className="task-instruction">
      <span className="field-label">Task</span> {text}
    </div>
  );
}

export function ProvenanceLine({ r }: { r: Review }) {
  const p = r.provenance;
  const who = r.reviewer_type === 'agent' ? `${p.reviewer?.display_name || 'AI agent'} (${p.model || 'model unknown'})` : r.reviewer_type === 'human' ? (p.reviewer ? p.reviewer.display_name || p.reviewer.email : 'Human reviewer') : [p.provider, p.model].filter(Boolean).join(' / ') || r.reviewer_type;
  return (
    <div className="prov">
      <Chip tone={r.reviewer_type === 'human' ? 'blue' : r.reviewer_type === 'agent' ? 'teal' : 'violet'}>{r.reviewer_type === 'agent' ? 'AI agent' : r.reviewer_type}</Chip>
      <strong>{who}</strong>
      {r.reviewer_type !== 'human' && (
        <span className="muted small mono">
          {p.model_version ? `v ${p.model_version}` : 'version n/a'} · rubric {p.rubric_version || 'n/a'}
        </span>
      )}
      <span className="muted small">{r.phase} · {fmtDate(p.executed_at || r.created_at)}{p.duration_ms != null ? ` · ${p.duration_ms} ms` : ''}</span>
    </div>
  );
}

export function FindingRow({ f, items, tracks, onSeek, onRemove }: { f: Finding; items?: AnnoItem[]; tracks?: SchemaTrack[]; onSeek?: (f: Finding) => void; onRemove?: () => void }) {
  const it = f.target_type === 'item' ? items?.find((i) => i.id === f.target_ref) : undefined;
  const target = f.target_type === 'item' ? (it ? describeItem(it, tracks || []) : `item ${f.target_ref}`) : f.target_type === 'field' ? `field “${f.target_ref}”` : 'episode';
  const hasTime = f.start_s != null;
  return (
    <li className="finding">
      <div className="finding-head">
        <StateChip state={f.kind} />
        <StateChip state={f.severity} />
        <span className="chip tone-gray">{f.category}</span>
        <span className="grow" />
        {f.confidence != null && <span className="muted small mono" title="Reviewer confidence">conf {f.confidence.toFixed(2)}</span>}
        {onRemove && <button className="btn small ghost" onClick={onRemove} aria-label="Remove finding">Remove</button>}
      </div>
      <div className="finding-body">{f.rationale || <span className="muted">(no rationale)</span>}</div>
      <div className="finding-foot">
        <span className="muted small">on {target}{f.stream ? ` · camera ${f.stream}` : ''}</span>
        {f.correction && <span className="muted small mono">correction: {JSON.stringify(f.correction)}</span>}
        {hasTime && (
          <button className="btn small" onClick={() => onSeek?.(f)} disabled={!onSeek} title="Seek to the evidence">
            ▶ {fmtTime(f.start_s)}{f.end_s != null && f.end_s !== f.start_s ? `–${fmtTime(f.end_s)}` : ''}
          </button>
        )}
      </div>
    </li>
  );
}

export function ReviewCard({ r, items, tracks, onSeek }: { r: Review; items?: AnnoItem[]; tracks?: SchemaTrack[]; onSeek?: (f: Finding) => void }) {
  return (
    <div className="review-card">
      <ProvenanceLine r={r} />
      <div className="review-verdict">
        {r.phase === 'blind' ? <Chip tone="purple">independent pass</Chip> : <>Verdict <StateChip state={r.verdict} /></>}
        {r.confidence != null && <span className="muted small mono">confidence {r.confidence.toFixed(2)}</span>}
      </div>
      {r.summary && <p className="review-summary">{r.summary}</p>}
      {r.findings.length > 0 ? (
        <ul className="finding-list">
          {r.findings.map((f, i) => <FindingRow key={f.id || i} f={f} items={items} tracks={tracks} onSeek={onSeek} />)}
        </ul>
      ) : (
        r.phase !== 'blind' && <p className="muted small">No findings.</p>
      )}
      {r.provenance.inputs && r.reviewer_type !== 'human' && (
        <details className="small">
          <summary className="muted">Inputs</summary>
          <pre className="code">{JSON.stringify(r.provenance.inputs, null, 2)}</pre>
        </details>
      )}
    </div>
  );
}
export function reasonLabel(r: string): string {
  return humanize(r);
}

/** Transport-only shortcuts for read-only views (Space, arrows, J/K/L). */
export function useTransportKeys(ctrl: import('@/lib/player').PlayerController, enabled = true) {
  useEffectKeys(ctrl, enabled);
}
function useEffectKeys(ctrl: import('@/lib/player').PlayerController, enabled: boolean) {
  useEffect(() => {
    if (!enabled) return;
    const onKey = (e: KeyboardEvent) => {
      const tgt = e.target as HTMLElement | null;
      if (tgt && (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.tagName === 'SELECT' || tgt.isContentEditable)) return;
      if (e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open]')) return;
      const k = e.key;
      if (k === ' ') {
        e.preventDefault();
        if (tgt && tgt.tagName === 'BUTTON') tgt.blur();
        ctrl.toggle();
      } else if (k === 'ArrowLeft' || k === 'ArrowRight') {
        e.preventDefault();
        const dir = k === 'ArrowLeft' ? -1 : 1;
        if (e.shiftKey) {
          if (ctrl.playing) ctrl.pause();
          ctrl.nudge(dir);
        } else ctrl.step(dir);
      } else if (k === 'k' || k === 'K') ctrl.pause();
      else if (k === 'l' || k === 'L') {
        if (ctrl.playing) ctrl.faster();
        else ctrl.play();
      } else if (k === 'j' || k === 'J') {
        if (ctrl.playing) ctrl.slower();
        else ctrl.nudge(-1);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [ctrl, enabled]);
}

/** Read-only bounding boxes for one camera at the current frame (review / adjudication / reports). */
export function ReadOnlyBoxes({ ctrl, camera, items, tracks, selectedId, onSelect }: {
  ctrl: PlayerController; camera: string; items: AnnoItem[]; tracks: SchemaTrack[]; selectedId?: string | null; onSelect?: (id: string) => void;
}) {
  const time = usePlayerTime(ctrl, Math.min(60, ctrl.fps));
  const tol = 0.5 / ctrl.fps + 1e-4;
  const boxes = items.filter((i) => i.type === 'bbox' && i.stream === camera && Math.abs((i.t ?? -9) - time) <= tol);
  if (!boxes.length) return null;
  return (
    <BBoxOverlay boxes={boxes} selectedId={selectedId || null} canDraw={false} readOnly color="#e8590c" colorOf={(it) => trackColor(tracks, it.track)}
      onSelect={(id) => onSelect?.(id)} onCreate={() => undefined} onUpdate={() => undefined} />
  );
}
