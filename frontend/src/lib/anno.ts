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
