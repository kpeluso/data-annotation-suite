'use client';
// Purpose-built annotation timeline: ruler, playhead, zoom/scroll, one lane per schema track per group,
// draggable/resizable bars, point markers, click-drag creation, snapping, telemetry sparklines.
import { PointerEvent as RPointerEvent, ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { AnnoItem, SchemaTrack, Telemetry } from '@/lib/types';
import { PlayerController } from '@/lib/player';
import { EDITOR_TYPES, RANGE_TYPES, clamp, itemEnd, itemStart, round3, trackColor } from '@/lib/anno';
import { fmtTime } from '@/lib/format';

export interface TimelineGroup {
  key: string;
  title?: string;
  items: AnnoItem[];
  editable?: boolean;
  /** Restrict lanes to these track keys (default: every schema track). */
  tracks?: string[];
  /** Hide lanes without items (read-only comparison groups). */
  hideEmpty?: boolean;
}
export interface Highlight { start: number; end: number; label: string; tone: 'red' | 'amber' | 'violet' | 'blue'; key: string }
export interface TimelineSel { group: string; id: string }

interface Props {
  ctrl: PlayerController;
  tracks: SchemaTrack[];
  groups: TimelineGroup[];
  selected?: TimelineSel | null;
  activeTrack?: string | null;
  onSelect?: (sel: TimelineSel | null) => void;
  onActiveTrack?: (key: string) => void;
  onCreate?: (group: string, track: SchemaTrack, start: number, end: number | null) => void;
  onUpdate?: (group: string, id: string, patch: Partial<AnnoItem>) => void;
  telemetry?: Telemetry[];
  highlights?: Highlight[];
  highlightsTitle?: string;
  onHighlight?: (h: Highlight) => void;
  toolbar?: ReactNode;
}

const LABEL_W = 196;
const SNAP_PX = 7;
const STEPS = [0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600];
const SPARK_COLORS = ['#2f6fed', '#e8590c', '#0e9f8e', '#7a5af8', '#b7791f', '#d64545', '#0b7285', '#868e96'];

type Drag =
  | { kind: 'move' | 'l' | 'r'; group: string; id: string; x0: number; s0: number; e0: number; point: boolean; s: number; e: number; moved: boolean }
  | { kind: 'create'; group: string; track: string; x0: number; t0: number; t1: number; moved: boolean }
  | { kind: 'scrub' };

export default function Timeline(props: Props) {
  const { ctrl, tracks, groups, selected, activeTrack, onSelect, onActiveTrack, onCreate, onUpdate, telemetry, highlights, onHighlight, toolbar } = props;
  const duration = ctrl.duration;
  const scrollRef = useRef<HTMLDivElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const headRef = useRef<HTMLDivElement>(null);
  const [viewW, setViewW] = useState(800);
  const [zoom, setZoom] = useState(1); // 1 = fit
  const [drag, setDrag] = useState<Drag | null>(null);
  const dragRef = useRef<Drag | null>(null);
  dragRef.current = drag;

  const fitPps = duration > 0 ? Math.max(1, (viewW - 24) / duration) : 100;
  const pps = fitPps * zoom;
  const width = Math.max(viewW - 2, duration * pps + 24);
  const ppsRef = useRef(pps);
  ppsRef.current = pps;

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setViewW(el.clientWidth));
    ro.observe(el);
    setViewW(el.clientWidth);
    return () => ro.disconnect();
  }, []);

  // playhead: moved imperatively every tick (no React re-render per frame)
  useEffect(() => {
    const place = (t: number) => {
      const h = headRef.current;
      if (h) h.style.transform = `translateX(${t * ppsRef.current}px)`;
      const sc = scrollRef.current;
      if (sc && ctrl.playing) {
        const x = t * ppsRef.current;
        if (x < sc.scrollLeft || x > sc.scrollLeft + sc.clientWidth - 40) sc.scrollLeft = Math.max(0, x - 60);
      }
    };
    place(ctrl.time);
    return ctrl.onTick(place);
  }, [ctrl, pps]);

  const zoomAt = useCallback((factor: number, clientX?: number) => {
    const sc = scrollRef.current;
    if (!sc) return;
    const rect = sc.getBoundingClientRect();
    const px = clientX != null ? clientX - rect.left : sc.clientWidth / 2;
    const tAt = (sc.scrollLeft + px) / ppsRef.current;
    setZoom((z) => {
      const nz = clamp(z * factor, 1, Math.max(1, (ctrl.fps * 14) / fitPps));
      requestAnimationFrame(() => {
        if (scrollRef.current) scrollRef.current.scrollLeft = Math.max(0, tAt * fitPps * nz - px);
      });
      return nz;
    });
  }, [ctrl.fps, fitPps]);

  useEffect(() => {
    const sc = scrollRef.current;
    if (!sc) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        zoomAt(e.deltaY < 0 ? 1.25 : 0.8, e.clientX);
      }
    };
    sc.addEventListener('wheel', onWheel, { passive: false });
    return () => sc.removeEventListener('wheel', onWheel);
  }, [zoomAt]);

  const timeAt = useCallback((clientX: number) => {
    const inner = innerRef.current;
    if (!inner) return 0;
    return clamp((clientX - inner.getBoundingClientRect().left) / ppsRef.current, 0, duration);
  }, [duration]);

  /** Snap to the playhead / neighbouring edges when close, otherwise to the frame grid. Alt disables. */
  const snap = useCallback((t: number, groupKey: string, exceptId: string | null, alt: boolean) => {
    if (alt) return round3(clamp(t, 0, duration));
    const cands: number[] = [ctrl.time, 0, duration];
    const g = groups.find((x) => x.key === groupKey);
    if (g) for (const it of g.items) if (it.id !== exceptId) cands.push(itemStart(it), itemEnd(it));
    let best = t;
    let bestD = SNAP_PX / ppsRef.current;
    for (const c of cands) {
      const d = Math.abs(c - t);
      if (d < bestD) {
        best = c;
        bestD = d;
      }
    }
    if (best === t) best = Math.round(t * ctrl.fps) / ctrl.fps;
    return round3(clamp(best, 0, duration));
  }, [ctrl, duration, groups]);

  // ---- pointer handling (captured on the element that started the gesture)
  const onMove = (e: RPointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    if (d.kind === 'scrub') {
      ctrl.seek(timeAt(e.clientX));
      return;
    }
    if (d.kind === 'create') {
      const t1 = snap(timeAt(e.clientX), d.group, null, e.altKey);
      setDrag({ ...d, t1, moved: d.moved || Math.abs(e.clientX - d.x0) > 3 });
      return;
    }
    const dt = (e.clientX - d.x0) / ppsRef.current;
    const moved = d.moved || Math.abs(e.clientX - d.x0) > 2;
    if (!moved) return;
    let s = d.s0;
    let en = d.e0;
    const minLen = 1 / ctrl.fps;
    if (d.point) {
      s = en = snap(d.s0 + dt, d.group, d.id, e.altKey);
    } else if (d.kind === 'move') {
      const len = d.e0 - d.s0;
      const s1 = snap(d.s0 + dt, d.group, d.id, e.altKey);
      const e1 = snap(d.e0 + dt, d.group, d.id, e.altKey);
      // prefer whichever edge actually snapped to something
      s = Math.abs(s1 - (d.s0 + dt)) <= Math.abs(e1 - (d.e0 + dt)) ? s1 : e1 - len;
      s = clamp(s, 0, Math.max(0, duration - len));
      en = s + len;
    } else if (d.kind === 'l') {
      s = Math.min(snap(d.s0 + dt, d.group, d.id, e.altKey), d.e0 - minLen);
    } else {
      en = Math.max(snap(d.e0 + dt, d.group, d.id, e.altKey), d.s0 + minLen);
    }
    setDrag({ ...d, s: round3(s), e: round3(en), moved });
  };
  const onUp = (e: RPointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    dragRef.current = null; // the event also bubbles to the lane: commit exactly once
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture?.(e.pointerId);
    } catch {
      /* capture was on a child */
    }
    setDrag(null);
    if (d.kind === 'scrub') return;
    if (d.kind === 'create') {
      const tr = tracks.find((t) => t.key === d.track);
      if (!tr) return;
      if (d.moved && RANGE_TYPES.has(tr.type)) {
        const a = Math.min(d.t0, d.t1);
        const b = Math.max(d.t0, d.t1);
        if (b - a >= 1 / ctrl.fps - 1e-6) onCreate?.(d.group, tr, a, b);
      } else {
        // plain click on empty lane: move the playhead there, clear selection
        ctrl.seek(ctrl.snap(timeAt(e.clientX)));
        onSelect?.(null);
      }
      return;
    }
    if (d.moved) onUpdate?.(d.group, d.id, d.point ? { t: d.s } : { start: d.s, end: d.e });
  };

  const startItemDrag = (e: RPointerEvent, g: TimelineGroup, it: AnnoItem, kind: 'move' | 'l' | 'r') => {
    e.stopPropagation();
    if (e.button !== 0) return;
    onSelect?.({ group: g.key, id: it.id });
    onActiveTrack?.(it.track);
    const point = !RANGE_TYPES.has(it.type);
    if (point) ctrl.seek(itemStart(it));
    if (!g.editable || !onUpdate || !EDITOR_TYPES.has(it.type)) return;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    setDrag({ kind, group: g.key, id: it.id, x0: e.clientX, s0: itemStart(it), e0: itemEnd(it), point, s: itemStart(it), e: itemEnd(it), moved: false });
  };
  const startLane = (e: RPointerEvent, g: TimelineGroup, tr: SchemaTrack) => {
    if (e.button !== 0) return;
    onActiveTrack?.(tr.key);
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    const t0 = snap(timeAt(e.clientX), g.key, null, e.altKey);
    if (g.editable && onCreate && EDITOR_TYPES.has(tr.type)) setDrag({ kind: 'create', group: g.key, track: tr.key, x0: e.clientX, t0, t1: t0, moved: false });
    else {
      ctrl.seek(ctrl.snap(timeAt(e.clientX)));
      onSelect?.(null);
    }
  };

  // ---- ruler ticks
  const ticks = useMemo(() => {
    const step = STEPS.find((s) => s * pps >= 64) || STEPS[STEPS.length - 1];
    const out: number[] = [];
    for (let t = 0; t <= duration + 1e-6; t += step) out.push(round3(t));
    return { step, marks: out };
  }, [pps, duration]);

  const lanes = useMemo(() => groups.map((g) => {
    const list = tracks.filter((t) => (!g.tracks || g.tracks.includes(t.key)) && (!g.hideEmpty || g.items.some((i) => i.track === t.key)));
    return { g, list };
  }), [groups, tracks]);

  const telem = (telemetry || []).filter((s) => s.preview && s.preview.t?.length > 1);

  return (
    <div className="tl" data-testid="timeline">
      <div className="tl-bar">
        <span className="tl-title">Timeline</span>
        {toolbar}
        <span className="tl-spacer" />
        <span className="muted tl-hint">{groups.some((g) => g.editable) ? 'Drag on a lane to create · drag edges to resize · Alt = no snapping · Ctrl+wheel = zoom' : 'Read-only · click an item to select it · click the ruler to seek · Ctrl+wheel = zoom'}</span>
        <div className="btn-group" role="group" aria-label="Zoom">
          <button className="btn small" onClick={() => zoomAt(0.667)} disabled={zoom <= 1} aria-label="Zoom out">−</button>
          <button className="btn small" onClick={() => setZoom(1)} disabled={zoom === 1}>Fit</button>
          <button className="btn small" onClick={() => zoomAt(1.5)} aria-label="Zoom in">+</button>
        </div>
      </div>
      <div className="tl-body">
        <div className="tl-labels" style={{ width: LABEL_W }}>
          <div className="tl-row ruler-label mono muted">{fmtTime(ticks.step, true)} / div</div>
          {highlights && highlights.length > 0 && <div className="tl-row lane-label"><span className="lane-name">{props.highlightsTitle || 'Issues'}</span></div>}
          {lanes.map(({ g, list }) => (
            <div key={g.key}>
              {g.title && <div className="tl-row group-label" title={`${g.title}${g.editable ? '' : ' (read-only)'}`}>{g.title}</div>}
              {list.map((tr) => {
                const n = g.items.filter((i) => i.track === tr.key).length;
                const isActive = g.editable && activeTrack === tr.key;
                return (
                  <button
                    key={tr.key}
                    type="button"
                    className={`tl-row lane-label${isActive ? ' active' : ''}`}
                    onClick={() => onActiveTrack?.(tr.key)}
                    title={`${tr.label || tr.key} — ${tr.type}${tr.required ? ' (required)' : ''}${EDITOR_TYPES.has(tr.type) ? '' : ' — read-only type'}`}
                  >
                    <span className="swatch" style={{ background: trackColor(tracks, tr.key) }} aria-hidden />
                    <span className="lane-name">{tr.label || tr.key}{tr.required && <span className="req"> *</span>}</span>
                    <span className="lane-meta mono">{n || ''}</span>
                  </button>
                );
              })}
              {list.length === 0 && <div className="tl-row lane-label muted">no items</div>}
            </div>
          ))}
          {telem.map((s) => (
            <div key={s.id} className="tl-row lane-label spark-label" title={(s.channels || []).join(', ')}>
              <span className="lane-name">{s.name}</span>
              <span className="lane-meta mono">{s.preview!.values.length}ch</span>
            </div>
          ))}
        </div>
        <div className="tl-scroll" ref={scrollRef}>
          <div className="tl-inner" ref={innerRef} style={{ width }}>
            <div
              className="tl-row ruler"
              onPointerDown={(e) => {
                (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
                setDrag({ kind: 'scrub' });
                ctrl.seek(timeAt(e.clientX));
              }}
              onPointerMove={onMove}
              onPointerUp={onUp}
              onPointerCancel={onUp}
            >
              {ticks.marks.map((t) => (
                <span key={t} className="tick" style={{ left: t * pps }}>
                  <span className="tick-label mono">{fmtTime(t, ticks.step < 1)}</span>
                </span>
              ))}
            </div>
            {highlights && highlights.length > 0 && (
              <div className="tl-row lane hl-lane">
                {highlights.map((h) => (
                  <button
                    key={h.key}
                    type="button"
                    className={`hl tone-${h.tone}`}
                    style={{ left: h.start * pps, width: Math.max(8, (h.end - h.start) * pps) }}
                    title={`${h.label} (${fmtTime(h.start)}–${fmtTime(h.end)})`}
                    onClick={() => {
                      ctrl.seek(h.start);
                      onHighlight?.(h);
                    }}
                  />
                ))}
              </div>
            )}
            {lanes.map(({ g, list }) => (
              <div key={g.key}>
                {g.title && <div className="tl-row group-row" />}
                {list.map((tr) => {
                  const color = trackColor(tracks, tr.key);
                  const items = g.items.filter((i) => i.track === tr.key);
                  const creating = drag && drag.kind === 'create' && drag.group === g.key && drag.track === tr.key && drag.moved ? drag : null;
                  const canEdit = !!g.editable && EDITOR_TYPES.has(tr.type);
                  return (
                    <div
                      key={tr.key}
                      className={`tl-row lane${g.editable && activeTrack === tr.key ? ' active' : ''}${canEdit ? ' editable' : ''}`}
                      data-track={tr.key}
                      data-group={g.key}
                      onPointerDown={(e) => startLane(e, g, tr)}
                      onPointerMove={onMove}
                      onPointerUp={onUp}
                      onPointerCancel={onUp}
                      onDoubleClick={(e) => {
                        if (canEdit && onCreate && !RANGE_TYPES.has(tr.type)) onCreate(g.key, tr, snap(timeAt(e.clientX), g.key, null, e.altKey), null);
                      }}
                    >
                      {items.map((it) => {
                        const isSel = selected?.group === g.key && selected.id === it.id;
                        const d = drag && drag.kind !== 'create' && drag.kind !== 'scrub' && drag.group === g.key && drag.id === it.id ? drag : null;
                        const s = d ? d.s : itemStart(it);
                        const en = d ? d.e : itemEnd(it);
                        if (RANGE_TYPES.has(it.type)) {
                          return (
                            <div
                              key={it.id}
                              className={`bar${isSel ? ' sel' : ''}${it.type === 'caption' ? ' caption' : ''}`}
                              style={{ left: s * pps, width: Math.max(3, (en - s) * pps), background: color, borderColor: color }}
                              data-item={it.id}
                              title={`${it.label || it.text || it.type} · ${fmtTime(s)}–${fmtTime(en)}`}
                              onPointerDown={(e) => startItemDrag(e, g, it, 'move')}
                              onPointerMove={onMove}
                              onPointerUp={onUp}
                              onPointerCancel={onUp}
                              onDoubleClick={(e) => e.stopPropagation()}
                            >
                              {canEdit && <span className="grip l" onPointerDown={(e) => startItemDrag(e, g, it, 'l')} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp} />}
                              <span className="bar-text">{it.type === 'caption' ? it.text || '(empty caption)' : it.label || it.text || '—'}</span>
                              {canEdit && <span className="grip r" onPointerDown={(e) => startItemDrag(e, g, it, 'r')} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp} />}
                            </div>
                          );
                        }
                        return (
                          <div
                            key={it.id}
                            className={`marker${isSel ? ' sel' : ''}${it.type === 'bbox' ? ' box' : ''}`}
                            style={{ left: s * pps, color }}
                            data-item={it.id}
                            title={`${it.label || it.type}${it.stream ? ` @${it.stream}` : ''} · ${fmtTime(s)}`}
                            onPointerDown={(e) => startItemDrag(e, g, it, 'move')}
                            onPointerMove={onMove}
                            onPointerUp={onUp}
                            onPointerCancel={onUp}
                            onDoubleClick={(e) => e.stopPropagation()}
                          >
                            <span className="marker-glyph" aria-hidden />
                            <span className="marker-text">{it.label || ''}</span>
                          </div>
                        );
                      })}
                      {creating && (
                        <div className="bar ghost" style={{ left: Math.min(creating.t0, creating.t1) * pps, width: Math.abs(creating.t1 - creating.t0) * pps, borderColor: color }} />
                      )}
                    </div>
                  );
                })}
                {list.length === 0 && <div className="tl-row lane" />}
              </div>
            ))}
            {telem.map((s) => <Spark key={s.id} s={s} pps={pps} width={width} />)}
            <div className="playhead" ref={headRef} aria-hidden><span /></div>
          </div>
        </div>
      </div>
    </div>
  );
}

function Spark({ s, pps, width }: { s: Telemetry; pps: number; width: number }) {
  const H = 34;
  const paths = useMemo(() => {
    const p = s.preview!;
    const mins = s.stats?.min || [];
    const maxs = s.stats?.max || [];
    return p.values.slice(0, 8).map((vals, j) => {
      let lo = typeof mins[j] === 'number' ? mins[j] : Math.min(...vals);
      let hi = typeof maxs[j] === 'number' ? maxs[j] : Math.max(...vals);
      if (!(hi > lo)) {
        hi = lo + 1;
        lo = lo - 1;
      }
      let d = '';
      for (let i = 0; i < vals.length; i++) {
        const v = vals[i];
        if (v == null || !isFinite(v)) continue;
        const x = (p.t[i] * pps).toFixed(1);
        const y = (H - 3 - ((v - lo) / (hi - lo)) * (H - 6)).toFixed(1);
        d += `${d ? 'L' : 'M'}${x} ${y}`;
      }
      return d;
    });
  }, [s, pps]);
  return (
    <div className="tl-row lane spark">
      <svg width={width} height={H} role="img" aria-label={`Telemetry ${s.name}`}>
        {paths.map((d, j) => <path key={j} d={d} fill="none" stroke={SPARK_COLORS[j % SPARK_COLORS.length]} strokeWidth={1.2} opacity={0.9} />)}
      </svg>
    </div>
  );
}
