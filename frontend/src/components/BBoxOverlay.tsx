'use client';
import { PointerEvent as RPointerEvent, useRef, useState } from 'react';
import type { AnnoItem, BBoxGeometry } from '@/lib/types';
import { clamp } from '@/lib/anno';

type Mode = 'draw' | 'move' | 'nw' | 'ne' | 'sw' | 'se';
interface DragState { mode: Mode; id: string | null; x0: number; y0: number; g0: BBoxGeometry; g: BBoxGeometry }

const r4 = (v: number) => Math.round(v * 10000) / 10000;
function norm(g: BBoxGeometry): BBoxGeometry {
  let { x, y, w, h } = g;
  if (w < 0) {
    x += w;
    w = -w;
  }
  if (h < 0) {
    y += h;
    h = -h;
  }
  x = clamp(x, 0, 1);
  y = clamp(y, 0, 1);
  w = clamp(w, 0, 1 - x);
  h = clamp(h, 0, 1 - y);
  return { kind: 'bbox', x: r4(x), y: r4(y), w: r4(w), h: r4(h) };
}

/** Boxes for one camera at the current frame. Coordinates are normalized 0..1 of the video frame. */
export default function BBoxOverlay({ boxes, selectedId, canDraw, readOnly, color, colorOf, onSelect, onCreate, onUpdate }: {
  boxes: AnnoItem[]; selectedId: string | null; canDraw: boolean; readOnly?: boolean; color: string; colorOf: (it: AnnoItem) => string;
  onSelect: (id: string) => void; onCreate: (g: BBoxGeometry) => void; onUpdate: (id: string, g: BBoxGeometry) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [drag, setDrag] = useState<DragState | null>(null);
  const dragRef = useRef<DragState | null>(null);
  dragRef.current = drag;

  const pos = (e: RPointerEvent) => {
    const r = ref.current!.getBoundingClientRect();
    return { x: clamp((e.clientX - r.left) / r.width, 0, 1), y: clamp((e.clientY - r.top) / r.height, 0, 1) };
  };
  const begin = (e: RPointerEvent, mode: Mode, it: AnnoItem | null) => {
    if (e.button !== 0 || readOnly) return;
    e.stopPropagation();
    e.preventDefault();
    const p = pos(e);
    const g0 = it ? (it.geometry as unknown as BBoxGeometry) : { x: p.x, y: p.y, w: 0, h: 0 };
    ref.current!.setPointerCapture(e.pointerId);
    setDrag({ mode, id: it?.id || null, x0: p.x, y0: p.y, g0, g: g0 });
  };
  const move = (e: RPointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    const p = pos(e);
    const dx = p.x - d.x0;
    const dy = p.y - d.y0;
    const g0 = d.g0;
    let g: BBoxGeometry;
    if (d.mode === 'draw') g = { x: d.x0, y: d.y0, w: dx, h: dy };
    else if (d.mode === 'move') g = { x: clamp(g0.x + dx, 0, 1 - g0.w), y: clamp(g0.y + dy, 0, 1 - g0.h), w: g0.w, h: g0.h };
    else {
      const left = d.mode === 'nw' || d.mode === 'sw';
      const top = d.mode === 'nw' || d.mode === 'ne';
      g = { x: left ? g0.x + dx : g0.x, y: top ? g0.y + dy : g0.y, w: left ? g0.w - dx : g0.w + dx, h: top ? g0.h - dy : g0.h + dy };
    }
    setDrag({ ...d, g });
  };
  const up = (e: RPointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    dragRef.current = null;
    try {
      ref.current?.releasePointerCapture(e.pointerId);
    } catch {
      /* not captured */
    }
    setDrag(null);
    const g = norm(d.g);
    if (d.mode === 'draw') {
      if (g.w > 0.01 && g.h > 0.01) onCreate(g);
    } else if (d.id && (g.w > 0.005 && g.h > 0.005)) {
      if (g.x !== d.g0.x || g.y !== d.g0.y || g.w !== d.g0.w || g.h !== d.g0.h) onUpdate(d.id, g);
    }
  };

  const style = (g: BBoxGeometry) => {
    const n = norm(g);
    return { left: `${n.x * 100}%`, top: `${n.y * 100}%`, width: `${n.w * 100}%`, height: `${n.h * 100}%` };
  };
  return (
    <div
      ref={ref}
      className={`bbox-layer${canDraw && !readOnly ? ' draw' : ''}`}
      onPointerDown={(e) => {
        if (canDraw) begin(e, 'draw', null);
      }}
      onPointerMove={move}
      onPointerUp={up}
      onPointerCancel={up}
      data-testid="bbox-layer"
    >
      {boxes.map((it) => {
        const g = drag && drag.id === it.id ? drag.g : (it.geometry as unknown as BBoxGeometry);
        if (!g || typeof g.x !== 'number') return null;
        const sel = selectedId === it.id;
        const c = colorOf(it);
        if (it.id.startsWith('~')) {   // in-between box (interpolated between two keyframes): shown, not editable
          return (
            <div key={it.id} className="bbox between" style={{ ...style(g), borderColor: c }} title="Between two box keyframes (interpolated for display). Step to a keyframe to edit.">
              <span className="bbox-tag" style={{ background: c }}>{it.label || 'box'}</span>
            </div>
          );
        }
        return (
          <div
            key={it.id}
            className={`bbox${sel ? ' sel' : ''}`}
            style={{ ...style(g), borderColor: c }}
            onPointerDown={(e) => {
              onSelect(it.id);
              begin(e, 'move', it);
            }}
          >
            <span className="bbox-tag" style={{ background: c }}>{it.label || 'box'}</span>
            {sel && !readOnly && (['nw', 'ne', 'sw', 'se'] as const).map((h) => (
              <span key={h} className={`bbox-h ${h}`} onPointerDown={(e) => begin(e, h, it)} />
            ))}
          </div>
        );
      })}
      {drag && drag.mode === 'draw' && <div className="bbox ghost" style={{ ...style(drag.g), borderColor: color }} />}
    </div>
  );
}
