export function fmtTime(s: number | null | undefined, ms = true): string {
  if (s == null || !isFinite(s)) return '–';
  const neg = s < 0;
  s = Math.abs(s);
  const m = Math.floor(s / 60);
  const rest = s - m * 60;
  const sec = ms ? rest.toFixed(3).padStart(6, '0') : Math.floor(rest).toString().padStart(2, '0');
  return `${neg ? '-' : ''}${m}:${sec}`;
}
export function fmtDur(s: number | null | undefined): string {
  if (s == null || !isFinite(s)) return '–';
  if (s < 60) return `${s.toFixed(1)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}
export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return '–';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '–';
  return d.toLocaleString(undefined, { year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}
export function fmtClock(d: Date | string): string {
  const x = typeof d === 'string' ? new Date(d) : d;
  return x.toLocaleTimeString(undefined, { hour12: false });
}
export function fmtAgo(iso: string | null | undefined): string {
  if (!iso) return '–';
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}
export function fmtPct(v: unknown, digits = 1): string {
  if (typeof v !== 'number' || !isFinite(v)) return 'n/a';
  return `${(v * 100).toFixed(digits)}%`;
}
export function fmtBytes(n: number | null | undefined): string {
  if (n == null) return '–';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${u[i]}`;
}
export function humanize(s: string | null | undefined): string {
  if (!s) return '';
  const t = s.replace(/[_.]/g, ' ');
  return t.charAt(0).toUpperCase() + t.slice(1);
}
/** Metrics are rates (0..1), counts or seconds; format by name. */
export function fmtMetric(name: string, v: unknown): string {
  if (v == null) return 'n/a';
  if (typeof v !== 'number') return String(v);
  if (name.endsWith('_rate') || name === 'schema_completeness' || name.endsWith('_coverage') || name === 'precision' || name === 'recall') return fmtPct(v);
  if (name.endsWith('_seconds')) return fmtDur(v);
  return Number.isInteger(v) ? String(v) : v.toFixed(3);
}
export function short(id: string | null | undefined, n = 8): string {
  return id ? id.slice(0, n) : '–';
}
