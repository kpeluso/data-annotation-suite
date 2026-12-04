'use client';
// The shared editing surface: synchronized multi-camera player + timeline + inspector.
// Used by the annotator workspace, the reviewer's blind pass and adjudication "corrected" decisions.
import { ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { AnnoItem, AnnoPayload, BBoxGeometry, Issue, LabelValue, SchemaTrack, Stream, TaskSchema, Telemetry } from '@/lib/types';
import { PlayerController, usePlayerTime } from '@/lib/player';
import { EDITOR_TYPES, RANGE_TYPES, clamp, describeItem, itemEnd, itemStart, newId, normalizePayload, round3, trackColor } from '@/lib/anno';
import { fmtTime } from '@/lib/format';
import { Transport, VideoGrid } from './Player';
import Timeline, { Highlight, TimelineGroup } from './Timeline';
import BBoxOverlay from './BBoxOverlay';
import { EpisodeFieldsForm } from './EpisodeFields';
import { IssueList, Kbd, Modal, Tabs } from './ui';

export interface EditorApi {
  seek: (t: number) => void;
  select: (id: string | null) => void;
  showTab: (key: string) => void;
}
export interface ExtraTab { key: string; label: string; badge?: ReactNode; tone?: string; render: (api: EditorApi) => ReactNode }

interface Props {
  ctrl: PlayerController;
  schema: TaskSchema;
  streams: Stream[];
  telemetry?: Telemetry[];
  initialPayload: AnnoPayload;
  onChange?: (p: AnnoPayload) => void;
  issues?: Issue[];
  readOnly?: boolean;
  /** Blind-review mode: only these tracks can be edited/shown. */
  restrictTracks?: string[];
  extraTabs?: ExtraTab[];
  initialTab?: string;
  /** Read-only lanes rendered under the editable ones (e.g. the other side in adjudication). */
  referenceGroups?: TimelineGroup[];
  highlights?: Highlight[];
  highlightsTitle?: string;
  onSaveNow?: () => void;
  banner?: ReactNode;
  groupTitle?: string;
}

const SHORTCUTS: [string, string][] = [
  ['Space', 'Play / pause'],
  ['← / →', 'Previous / next frame (Shift = 1 second)'],
  ['K', 'Pause'],
  ['L', 'Play; press again to speed up'],
  ['J', 'Slow down; when paused, jump back 1 second'],
  ['I / O', 'Set start / end of the selected segment to the playhead'],
  ['N', 'New item at the playhead on the active lane'],
  ['1 – 9', 'Pick label (selected item, else the label for new items)'],
  ['Delete', 'Remove the selected item'],
  ['Esc', 'Clear selection'],
  ['Ctrl/Cmd + Z', 'Undo (Shift = redo)'],
  ['Ctrl/Cmd + S', 'Save now'],
  ['?', 'This help'],
];

export default function AnnotationEditor(props: Props) {
  const { ctrl, schema, streams, telemetry, onChange, issues, readOnly, restrictTracks, extraTabs, referenceGroups, onSaveNow } = props;
  const allTracks = useMemo(() => schema.tracks || [], [schema]);
  const tracks = useMemo(() => (restrictTracks ? allTracks.filter((t) => restrictTracks.includes(t.key)) : allTracks), [allTracks, restrictTracks]);
  const fields = schema.episode_fields || [];
  const duration = ctrl.duration;

  const [payload, setPayload] = useState<AnnoPayload>(() => normalizePayload(props.initialPayload));
  const payloadRef = useRef(payload);
  payloadRef.current = payload;
  const undo = useRef<AnnoPayload[]>([]);
  const redo = useRef<AnnoPayload[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [activeTrack, setActiveTrack] = useState<string | null>(() => tracks.find((t) => EDITOR_TYPES.has(t.type))?.key || null);
  const [camera, setCamera] = useState<string | null>(streams[0]?.camera || null);
  const [pickLabel, setPickLabel] = useState<Record<string, string>>({});
  const [tab, setTab] = useState(props.initialTab || 'item');
  const [help, setHelp] = useState(false);
  const [focusField, setFocusField] = useState<string | null>(null);
  const time = usePlayerTime(ctrl, Math.min(60, ctrl.fps));

  const commit = useCallback((next: AnnoPayload) => {
    undo.current.push(payloadRef.current);
    if (undo.current.length > 100) undo.current.shift();
    redo.current = [];
    payloadRef.current = next;
    setPayload(next);
    onChange?.(next);
  }, [onChange]);
  const doUndo = useCallback((back: boolean) => {
    const from = back ? undo.current : redo.current;
    const to = back ? redo.current : undo.current;
    const prev = from.pop();
    if (!prev) return;
    to.push(payloadRef.current);
    payloadRef.current = prev;
    setPayload(prev);
    onChange?.(prev);
  }, [onChange]);

  const selected = payload.items.find((i) => i.id === selectedId) || null;
  const trackOf = useCallback((key: string | null | undefined): SchemaTrack | undefined => allTracks.find((t) => t.key === key), [allTracks]);
  const selTrack = trackOf(selected?.track);
  const actTrack = trackOf(activeTrack);

  const updateItem = useCallback((id: string, patch: Partial<AnnoItem>) => {
    const p = payloadRef.current;
    commit({ ...p, items: p.items.map((i) => (i.id === id ? { ...i, ...patch } : i)) });
  }, [commit]);
  const removeItem = useCallback((id: string) => {
    const p = payloadRef.current;
    commit({ ...p, items: p.items.filter((i) => i.id !== id) });
    setSelectedId(null);
  }, [commit]);
  const setLabelValue = useCallback((key: string, v: LabelValue) => {
    const p = payloadRef.current;
    commit({ ...p, episode_labels: { ...p.episode_labels, [key]: v } });
  }, [commit]);

  const defaultLabel = useCallback((tr: SchemaTrack): string | undefined => pickLabel[tr.key] || tr.labels?.[0] || undefined, [pickLabel]);

  const createItem = useCallback((tr: SchemaTrack, start: number, end: number | null, geometry?: BBoxGeometry, stream?: string) => {
    if (readOnly || !EDITOR_TYPES.has(tr.type)) return;
    const p = payloadRef.current;
    const it: AnnoItem = { id: newId(tr.key.slice(0, 3)), track: tr.key, type: tr.type };
    const label = defaultLabel(tr);
    if (label) it.label = label;
    if (RANGE_TYPES.has(tr.type)) {
      let e = end ?? Math.min(duration, start + 1);
      if (end == null && tr.type === 'segment' && !tr.allow_overlap) {
        // do not run into the next segment on a no-overlap lane
        const nextStart = p.items.filter((i) => i.track === tr.key && (i.start ?? 0) > start + 1e-6).reduce((m, i) => Math.min(m, i.start ?? m), Infinity);
        e = Math.min(e, nextStart);
      }
      if (e - start < 1 / ctrl.fps) e = Math.min(duration, start + 1 / ctrl.fps);
      it.start = round3(start);
      it.end = round3(e);
      if (tr.type === 'caption') it.text = '';
    } else {
      it.t = round3(start);
      if (tr.type === 'bbox') {
        it.stream = stream || camera || streams[0]?.camera;
        it.geometry = { ...(geometry || { kind: 'bbox', x: 0.4, y: 0.4, w: 0.2, h: 0.2 }) };
      }
    }
    commit({ ...p, items: [...p.items, it] });
    setSelectedId(it.id);
    setActiveTrack(tr.key);
    setTab('item');
  }, [readOnly, defaultLabel, duration, ctrl.fps, camera, streams, commit]);

  const select = useCallback((id: string | null) => {
    setSelectedId(id);
    if (id) {
      const it = payloadRef.current.items.find((i) => i.id === id);
      if (it) {
        setActiveTrack(it.track);
        if (it.stream) setCamera(it.stream);
        setTab('item');
      }
    }
  }, []);
  const api = useMemo<EditorApi>(() => ({
    seek: (t) => ctrl.seek(clamp(t, 0, ctrl.duration)),
    select: (id) => {
      select(id);
      const it = id ? payloadRef.current.items.find((i) => i.id === id) : null;
      if (it) ctrl.seek(itemStart(it));
    },
    showTab: setTab,
  }), [ctrl, select]);

  const pickIssue = useCallback((i: Issue) => {
    if (i.target_type === 'item' && i.target_ref && payloadRef.current.items.some((x) => x.id === i.target_ref)) {
      api.select(i.target_ref);
      if (i.start != null) ctrl.seek(i.start);
      return;
    }
    if (i.target_type === 'field' && i.target_ref) {
      if (i.target_ref.startsWith('track:')) {
        setActiveTrack(i.target_ref.slice(6));
        setSelectedId(null);
        setTab('item');
      } else {
        setTab('episode');
        setFocusField(i.target_ref);
        setTimeout(() => setFocusField(null), 1600);
      }
    }
    if (i.start != null) ctrl.seek(i.start);
  }, [api, ctrl]);

  // ---- keyboard
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tgt = e.target as HTMLElement | null;
      const typing = !!tgt && (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.tagName === 'SELECT' || tgt.isContentEditable);
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === 's') {
        e.preventDefault();
        onSaveNow?.();
        return;
      }
      if (document.querySelector('dialog[open]')) return;
      if (typing) {
        if (e.key === 'Escape') tgt?.blur();
        return;
      }
      if (mod && e.key.toLowerCase() === 'z') {
        e.preventDefault();
        if (!readOnly) doUndo(!e.shiftKey);
        return;
      }
      if (mod || e.altKey) return;
      const k = e.key;
      const sel = payloadRef.current.items.find((i) => i.id === selectedId) || null;
      const selTr = sel ? trackOf(sel.track) : undefined;
      const act = trackOf(activeTrack);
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
      } else if (k === '?') setHelp(true);
      else if (k === 'Escape') setSelectedId(null);
      else if (readOnly) return;
      else if ((k === 'i' || k === 'I') && sel && RANGE_TYPES.has(sel.type)) {
        const t = round3(ctrl.time);
        if (t < (sel.end ?? 0)) updateItem(sel.id, { start: t });
      } else if ((k === 'o' || k === 'O') && sel && RANGE_TYPES.has(sel.type)) {
        const t = round3(ctrl.time);
        if (t > (sel.start ?? 0)) updateItem(sel.id, { end: t });
      } else if ((k === 'i' || k === 'I' || k === 'o' || k === 'O') && sel && !RANGE_TYPES.has(sel.type)) {
        updateItem(sel.id, { t: round3(ctrl.time) });
      } else if (k === 'n' || k === 'N') {
        if (act) createItem(act, round3(ctrl.snap(ctrl.time)), null);
      } else if (k === 'Delete' || k === 'Backspace') {
        if (sel) {
          e.preventDefault();
          removeItem(sel.id);
        }
      } else if (/^[1-9]$/.test(k)) {
        const tr = selTr || act;
        const lab = tr?.labels?.[Number(k) - 1];
        if (!tr || !lab) return;
        if (sel) updateItem(sel.id, { label: lab });
        setPickLabel((m) => ({ ...m, [tr.key]: lab }));
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [ctrl, selectedId, activeTrack, readOnly, trackOf, updateItem, removeItem, createItem, doUndo, onSaveNow]);

  // ---- derived
  const visibleItems = useMemo(() => (restrictTracks ? payload.items.filter((i) => restrictTracks.includes(i.track)) : payload.items), [payload.items, restrictTracks]);
  const storedItems = useMemo(() => payload.items.filter((i) => !EDITOR_TYPES.has(i.type)), [payload.items]);
  const errCount = (issues || []).filter((i) => i.severity === 'error').length;
  const warnCount = (issues || []).length - errCount;
  const issuesByField = useMemo(() => {
    const m: Record<string, string[]> = {};
    for (const i of issues || []) if (i.target_type === 'field' && i.target_ref && !i.target_ref.startsWith('track:')) (m[i.target_ref] ||= []).push(i.message);
    return m;
  }, [issues]);
  const groups = useMemo<TimelineGroup[]>(() => [
    { key: 'main', title: props.groupTitle || (referenceGroups?.length ? 'Editing' : undefined), items: visibleItems, editable: !readOnly, tracks: restrictTracks },
    ...(referenceGroups || []),
  ], [visibleItems, readOnly, restrictTracks, referenceGroups, props.groupTitle]);
  const frameTol = 0.5 / ctrl.fps + 1e-4;
  const bboxTracks = tracks.filter((t) => t.type === 'bbox');

  const tabs = [
    { key: 'item', label: 'Item' },
    { key: 'episode', label: 'Episode', badge: Object.keys(issuesByField).length || undefined, tone: 'amber' },
    { key: 'issues', label: 'Validation', badge: errCount || warnCount || undefined, tone: errCount ? 'red' : 'amber' },
    ...(storedItems.length ? [{ key: 'stored', label: 'Other', badge: storedItems.length }] : []),
    ...(extraTabs || []).map((t) => ({ key: t.key, label: t.label, badge: t.badge, tone: t.tone })),
  ];
  const extra = extraTabs?.find((t) => t.key === tab);
  const step = round3(1 / ctrl.fps);
  const numPatch = (key: 'start' | 'end' | 't' | 'confidence', raw: string) => {
    if (!selected) return;
    if (raw === '') {
      if (key === 'confidence') updateItem(selected.id, { confidence: null });
      return;
    }
    const v = Number(raw);
    if (!isFinite(v)) return;
    updateItem(selected.id, { [key]: key === 'confidence' ? clamp(v, 0, 1) : round3(clamp(v, 0, duration)) });
  };

  return (
    <div className="editor">
      {props.banner}
      <div className="editor-top">
        <section className="editor-video" aria-label="Video">
          <VideoGrid
            ctrl={ctrl}
            streams={streams}
            activeCamera={bboxTracks.length ? camera : null}
            onPickCamera={bboxTracks.length ? setCamera : undefined}
            renderOverlay={bboxTracks.length ? (s) => (
              <BBoxOverlay
                boxes={payload.items.filter((i) => i.type === 'bbox' && i.stream === s.camera && Math.abs((i.t ?? -9) - time) <= frameTol)}
                selectedId={selectedId}
                canDraw={!readOnly && actTrack?.type === 'bbox'}
                readOnly={readOnly}
                color={actTrack ? trackColor(allTracks, actTrack.key) : '#e8590c'}
                colorOf={(it) => trackColor(allTracks, it.track)}
                onSelect={(id) => select(id)}
                onCreate={(g) => {
                  if (actTrack) createItem(actTrack, round3(ctrl.snap(ctrl.time)), null, g, s.camera);
                }}
                onUpdate={(id, g) => updateItem(id, { geometry: { ...g } })}
              />
            ) : undefined}
          />
          <Transport ctrl={ctrl} />
        </section>
        <aside className="editor-side" aria-label="Inspector">
          <div className="side-head">
            <Tabs small tabs={tabs} value={tab} onChange={setTab} />
            <button className="btn ghost icon" onClick={() => setHelp(true)} title="Keyboard shortcuts (?)" aria-label="Keyboard shortcuts">?</button>
          </div>
          <div className="side-body">
            {tab === 'item' && !selected && (
              <div className="inspector">
                <h3>Active lane</h3>
                {actTrack ? (
                  <>
                    <p>
                      <span className="swatch" style={{ background: trackColor(allTracks, actTrack.key) }} aria-hidden /> <strong>{actTrack.label || actTrack.key}</strong>{' '}
                      <span className="chip tone-slate">{actTrack.type}</span>
                      {actTrack.required && <span className="chip tone-amber">required</span>}
                      {actTrack.type === 'segment' && !actTrack.allow_overlap && <span className="chip tone-gray">no overlap</span>}
                    </p>
                    {!EDITOR_TYPES.has(actTrack.type) && <p className="note note-info">Items of type “{actTrack.type}” are stored and shown read-only; there is no editor for them yet.</p>}
                    {!!actTrack.labels?.length && (
                      <>
                        <div className="field-label">Label for new items</div>
                        <div className="label-palette">
                          {actTrack.labels.map((l, i) => (
                            <button key={l} type="button" className={`pill${(pickLabel[actTrack.key] || actTrack.labels![0]) === l ? ' on' : ''}`} disabled={readOnly} onClick={() => setPickLabel((m) => ({ ...m, [actTrack.key]: l }))}>
                              {i < 9 && <Kbd>{i + 1}</Kbd>} {l}
                            </button>
                          ))}
                        </div>
                      </>
                    )}
                    {!readOnly && EDITOR_TYPES.has(actTrack.type) && (
                      <p>
                        <button className="btn" onClick={() => createItem(actTrack, round3(ctrl.snap(ctrl.time)), null)} data-testid="new-item">
                          New {actTrack.type.replace('_', ' ')} at playhead <Kbd>N</Kbd>
                        </button>
                      </p>
                    )}
                    <p className="muted small">
                      {actTrack.type === 'bbox'
                        ? 'Pause on the frame, then drag on a camera to draw a box. Drag a box to move it; drag its corners to resize.'
                        : RANGE_TYPES.has(actTrack.type)
                          ? 'Drag on the lane to create a segment, or press N. Select a segment, then I / O set its start / end to the playhead.'
                          : 'Double-click the lane or press N to add a marker at that time.'}
                    </p>
                  </>
                ) : (
                  <p className="muted">Click a lane in the timeline to make it active.</p>
                )}
                <h3>Items ({visibleItems.length})</h3>
                <ul className="item-list">
                  {[...visibleItems].sort((a, b) => itemStart(a) - itemStart(b)).map((it) => (
                    <li key={it.id}>
                      <button type="button" onClick={() => api.select(it.id)}>
                        <span className="swatch" style={{ background: trackColor(allTracks, it.track) }} aria-hidden />
                        <span className="grow">{describeItem(it, allTracks)}</span>
                        <span className="mono muted">{fmtTime(itemStart(it))}</span>
                      </button>
                    </li>
                  ))}
                  {!visibleItems.length && <li className="muted">Nothing yet.</li>}
                </ul>
              </div>
            )}
            {tab === 'item' && selected && (
              <div className="inspector" data-testid="inspector">
                <div className="insp-head">
                  <span className="swatch" style={{ background: trackColor(allTracks, selected.track) }} aria-hidden />
                  <strong>{selTrack?.label || selected.track}</strong>
                  <span className="chip tone-slate">{selected.type}</span>
                  <span className="grow" />
                  <button className="btn small ghost" onClick={() => setSelectedId(null)}>Close</button>
                </div>
                {!EDITOR_TYPES.has(selected.type) ? (
                  <pre className="code">{JSON.stringify(selected, null, 2)}</pre>
                ) : (
                  <>
                    {selTrack?.labels?.length ? (
                      <label className="field">
                        <span className="field-label">Label</span>
                        <select value={selected.label || ''} disabled={readOnly} onChange={(e) => updateItem(selected.id, { label: e.target.value })}>
                          {!selTrack.labels.includes(selected.label || '') && <option value={selected.label || ''}>{selected.label || '— choose —'}</option>}
                          {selTrack.labels.map((l, i) => <option key={l} value={l}>{i < 9 ? `${i + 1}  ` : ''}{l}</option>)}
                        </select>
                      </label>
                    ) : selected.type !== 'caption' ? (
                      <label className="field">
                        <span className="field-label">Label</span>
                        <input value={selected.label || ''} disabled={readOnly} onChange={(e) => updateItem(selected.id, { label: e.target.value })} placeholder="free-text label" />
                      </label>
                    ) : null}
                    {RANGE_TYPES.has(selected.type) ? (
                      <div className="row2">
                        <label className="field">
                          <span className="field-label">Start (s)</span>
                          <span className="input-row">
                            <input type="number" min={0} max={duration} step={step} value={selected.start ?? ''} disabled={readOnly} onChange={(e) => numPatch('start', e.target.value)} />
                            <button className="btn small" disabled={readOnly} title="Set to playhead (I)" onClick={() => time < (selected.end ?? 0) && updateItem(selected.id, { start: round3(time) })}>⇤</button>
                          </span>
                        </label>
                        <label className="field">
                          <span className="field-label">End (s)</span>
                          <span className="input-row">
                            <input type="number" min={0} max={duration} step={step} value={selected.end ?? ''} disabled={readOnly} onChange={(e) => numPatch('end', e.target.value)} />
                            <button className="btn small" disabled={readOnly} title="Set to playhead (O)" onClick={() => time > (selected.start ?? 0) && updateItem(selected.id, { end: round3(time) })}>⇥</button>
                          </span>
                        </label>
                      </div>
                    ) : (
                      <label className="field">
                        <span className="field-label">Time (s)</span>
                        <span className="input-row">
                          <input type="number" min={0} max={duration} step={step} value={selected.t ?? ''} disabled={readOnly} onChange={(e) => numPatch('t', e.target.value)} />
                          <button className="btn small" disabled={readOnly} title="Set to playhead" onClick={() => updateItem(selected.id, { t: round3(time) })}>⇤</button>
                        </span>
                      </label>
                    )}
                    {RANGE_TYPES.has(selected.type) && (
                      <p className="muted small mono">length {((selected.end ?? 0) - (selected.start ?? 0)).toFixed(3)} s · {Math.round(((selected.end ?? 0) - (selected.start ?? 0)) * ctrl.fps)} frames</p>
                    )}
                    {selected.type === 'bbox' && (
                      <>
                        <label className="field">
                          <span className="field-label">Camera</span>
                          <select value={selected.stream || ''} disabled={readOnly} onChange={(e) => updateItem(selected.id, { stream: e.target.value })}>
                            {streams.map((s) => <option key={s.id} value={s.camera}>{s.camera}</option>)}
                          </select>
                        </label>
                        <div className="row4">
                          {(['x', 'y', 'w', 'h'] as const).map((k) => (
                            <label className="field" key={k}>
                              <span className="field-label">{k}</span>
                              <input
                                type="number" min={0} max={1} step={0.005} disabled={readOnly}
                                value={Number(((selected.geometry as unknown as BBoxGeometry)?.[k] ?? 0).toFixed(4))}
                                onChange={(e) => updateItem(selected.id, { geometry: { ...(selected.geometry || {}), kind: 'bbox', [k]: clamp(Number(e.target.value) || 0, 0, 1) } })}
                              />
                            </label>
                          ))}
                        </div>
                        {Math.abs((selected.t ?? 0) - time) > frameTol && (
                          <p className="note note-info">This box is on the frame at {fmtTime(selected.t)}. <button className="link" onClick={() => ctrl.seek(selected.t ?? 0)}>Go there</button></p>
                        )}
                      </>
                    )}
                    <label className="field">
                      <span className="field-label">{selected.type === 'caption' ? 'Caption text' : 'Description'}{(selected.type === 'caption' || selTrack?.text_required) && <span className="req"> *</span>}</span>
                      <textarea rows={selected.type === 'caption' ? 4 : 2} value={selected.text || ''} disabled={readOnly} onChange={(e) => updateItem(selected.id, { text: e.target.value })} />
                    </label>
                    <label className="field">
                      <span className="field-label">Confidence (0–1, optional)</span>
                      <input type="number" min={0} max={1} step={0.05} value={selected.confidence ?? ''} disabled={readOnly} onChange={(e) => numPatch('confidence', e.target.value)} />
                    </label>
                    {(issues || []).some((i) => i.target_ref === selected.id) && (
                      <IssueList issues={(issues || []).filter((i) => i.target_ref === selected.id)} />
                    )}
                    {!readOnly && (
                      <p className="insp-actions">
                        <button className="btn" onClick={() => ctrl.seek(itemStart(selected))}>Go to start</button>
                        {RANGE_TYPES.has(selected.type) && <button className="btn" onClick={() => ctrl.seek(itemEnd(selected))}>Go to end</button>}
                        <span className="grow" />
                        <button className="btn danger" onClick={() => removeItem(selected.id)} data-testid="delete-item">Delete <Kbd>Del</Kbd></button>
                      </p>
                    )}
                    <p className="muted small mono">id {selected.id}</p>
                  </>
                )}
              </div>
            )}
            {tab === 'episode' && (
              <EpisodeFieldsForm fields={fields} values={payload.episode_labels} onChange={setLabelValue} readOnly={readOnly} issuesByField={issuesByField} focusKey={focusField} />
            )}
            {tab === 'issues' && (
              <div>
                {issues === undefined ? (
                  <p className="muted">Validation runs on the server each time the draft is saved.</p>
                ) : issues.length === 0 ? (
                  <p className="note note-ok">No validation issues in the last saved draft.</p>
                ) : (
                  <>
                    <p className="muted small">{errCount} error(s) block submission · {warnCount} warning(s). Click an issue to jump to it.</p>
                    <IssueList issues={issues} onPick={pickIssue} />
                  </>
                )}
              </div>
            )}
            {tab === 'stored' && (
              <div>
                <p className="muted small">These item types are stored, validated and exported, but have no dedicated editor yet. They are kept unchanged.</p>
                <ul className="item-list">
                  {storedItems.map((it) => (
                    <li key={it.id}>
                      <button type="button" onClick={() => ctrl.seek(itemStart(it))}>
                        <span className="chip tone-slate">{it.type}</span>
                        <span className="grow">{it.label || it.track}</span>
                        <span className="mono muted">{fmtTime(itemStart(it))}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {extra && extra.render(api)}
          </div>
        </aside>
      </div>
      <Timeline
        ctrl={ctrl}
        tracks={allTracks}
        groups={groups}
        selected={selectedId ? { group: 'main', id: selectedId } : null}
        activeTrack={activeTrack}
        onSelect={(s) => (s && s.group === 'main' ? select(s.id) : setSelectedId(null))}
        onActiveTrack={(k) => {
          if (!restrictTracks || restrictTracks.includes(k)) setActiveTrack(k);
        }}
        onCreate={(_g, tr, s, e) => createItem(tr, s, e)}
        onUpdate={(_g, id, patch) => updateItem(id, patch)}
        telemetry={telemetry}
        highlights={props.highlights}
        highlightsTitle={props.highlightsTitle}
      />
      {help && (
        <Modal title="Keyboard shortcuts" onClose={() => setHelp(false)}>
          <table className="table compact">
            <tbody>
              {SHORTCUTS.map(([k, d]) => (
                <tr key={k}><th scope="row"><Kbd>{k}</Kbd></th><td>{d}</td></tr>
              ))}
            </tbody>
          </table>
          <p className="muted small">Shortcuts are ignored while typing in a field (press Esc to leave it).</p>
        </Modal>
      )}
    </div>
  );
}
