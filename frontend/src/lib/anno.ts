import type { AnnoItem, AnnoPayload, SchemaTrack, TaskSchema } from './types';

export const ANNOTATION_FORMAT = 'das.annotation/v1';
/** Mirrors ITEM_TYPES in backend/das/anno.py: types with a dedicated editor. Everything else is "stored" (read-only here). */
export const EDITOR_TYPES = new Set(['segment', 'event', 'caption', 'frame_label', 'bbox']);
export const RANGE_TYPES = new Set(['segment', 'caption', 'gripper_state', 'sensor_range']);
export const POINT_TYPES = new Set(['event', 'frame_label', 'bbox', 'polygon', 'keypoints', 'mask', 'pose']);

const FALLBACK_COLORS = ['#2f6fed', '#0e9f8e', '#b7791f', '#d64545', '#7a5af8', '#e8590c', '#0b7285', '#a61e4d'];

export function emptyPayload(): AnnoPayload {
  return { format: ANNOTATION_FORMAT, episode_labels: {}, items: [] };
}
export function normalizePayload(p: Partial<AnnoPayload> | null | undefined): AnnoPayload {
  return { format: ANNOTATION_FORMAT, episode_labels: { ...(p?.episode_labels || {}) }, items: [...(p?.items || [])] };
}
export function trackColor(tracks: SchemaTrack[], key: string): string {
  const i = tracks.findIndex((t) => t.key === key);
  const t = tracks[i];
  return t?.color || FALLBACK_COLORS[(i < 0 ? 0 : i) % FALLBACK_COLORS.length];
}
export function isRange(it: Pick<AnnoItem, 'type'>): boolean {
  return RANGE_TYPES.has(it.type);
}
export function itemStart(it: AnnoItem): number {
  return (isRange(it) ? it.start : it.t) ?? it.start ?? it.t ?? 0;
}
export function itemEnd(it: AnnoItem): number {
  return (isRange(it) ? it.end : it.t) ?? it.end ?? it.t ?? 0;
}
export function newId(prefix = 'i'): string {
  const r = typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).slice(2, 10);
  return `${prefix}_${r}`;
}
export function round3(v: number): number {
  return Math.round(v * 1000) / 1000;
}
export function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}
export function tracksOf(schema: TaskSchema | undefined | null): SchemaTrack[] {
  return schema?.tracks || [];
}
export function describeItem(it: AnnoItem, tracks: SchemaTrack[]): string {
  const tr = tracks.find((t) => t.key === it.track);
  const name = it.label || (it.text ? `“${it.text.slice(0, 40)}”` : it.type);
  return `${tr?.label || it.track}: ${name}`;
}

/** Boxes to draw on one camera at `time`.
 * A box item is a keyframe at one instant (SAM writes one per second), so showing only exact matches makes boxes flash
 * for a single frame during playback. Between two keyframes of the same object that are at most `maxGap` seconds apart,
 * an in-between box is drawn (linearly interpolated). In-between boxes have an id starting with "~" and are display-only:
 * nothing is added to the annotation. "Same object" = same track, label and SAM object id; a chain with two boxes at
 * the same instant is ambiguous and is not interpolated. */
export function boxesAt(items: AnnoItem[], camera: string, time: number, tol: number, maxGap = 2.5): AnnoItem[] {
  const all = items.filter((i) => i.type === 'bbox' && i.stream === camera && typeof i.t === 'number');
  const out = all.filter((i) => Math.abs((i.t as number) - time) <= tol);
  const exact = new Set<string>();
  const chains = new Map<string, AnnoItem[]>();
  for (const i of all) {
    const k = `${i.track}|${i.label ?? ''}|${(i.attrs as { object_id?: unknown } | undefined)?.object_id ?? ''}`;
    if (Math.abs((i.t as number) - time) <= tol) exact.add(k);
    const c = chains.get(k);
    if (c) c.push(i);
    else chains.set(k, [i]);
  }
  for (const [k, c] of chains) {
    if (exact.has(k) || c.length < 2) continue;
    c.sort((a, b) => (a.t as number) - (b.t as number));
    if (c.some((x, n) => n > 0 && x.t === c[n - 1].t)) continue;
    const n = c.findIndex((x) => (x.t as number) > time);
    if (n <= 0) continue;
    const a = c[n - 1], b = c[n];
    const ta = a.t as number, tb = b.t as number;
    const ga = a.geometry as { x?: number; y?: number; w?: number; h?: number } | undefined, gb = b.geometry as typeof ga;
    if (tb - ta > maxGap || !ga || !gb || [ga.x, ga.y, ga.w, ga.h, gb.x, gb.y, gb.w, gb.h].some((v) => typeof v !== 'number')) continue;
    const f = (time - ta) / (tb - ta);
    const mix = (p: number, q: number) => p + (q - p) * f;
    out.push({ ...a, id: `~${a.id}`, t: time, geometry: { kind: 'bbox', x: mix(ga.x!, gb.x!), y: mix(ga.y!, gb.y!), w: mix(ga.w!, gb.w!), h: mix(ga.h!, gb.h!) } });
  }
  return out;
}
