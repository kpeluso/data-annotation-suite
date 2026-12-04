// Direct-to-object-storage uploads with presigned URLs issued by the API. The file bytes never pass
// through the API or this app's server. Multipart uploads are resumable: parts already stored are skipped.
import { ApiError, get, post } from './api';

export interface UploadTicket {
  asset_id: string;
  mode: 'single' | 'multipart';
  url?: string;
  headers?: Record<string, string>;
  part_size?: number;
  part_count?: number;
  expires_in?: number;
}
export interface UploadSpec { file: File; kind: 'video' | 'telemetry' | 'metadata' | 'other'; camera?: string | null; start_offset_s?: number }

const EXT_TYPES: Record<string, string> = {
  mp4: 'video/mp4', m4v: 'video/mp4', mov: 'video/quicktime', mkv: 'video/x-matroska', webm: 'video/webm', avi: 'video/x-msvideo',
  json: 'application/json', csv: 'text/csv', parquet: 'application/vnd.apache.parquet', npz: 'application/octet-stream',
};
export const VIDEO_EXT = ['.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v'];
export function isVideoFile(name: string): boolean {
  const n = name.toLowerCase();
  return VIDEO_EXT.some((e) => n.endsWith(e));
}
export function contentTypeOf(file: File): string {
  if (file.type) return file.type;
  const ext = file.name.split('.').pop()?.toLowerCase() || '';
  return EXT_TYPES[ext] || 'application/octet-stream';
}

function putBlob(url: string, body: Blob, headers: Record<string, string>, onProgress: (loaded: number) => void, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', url);
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => onProgress(e.loaded);
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300 ? resolve() : reject(new ApiError(xhr.status, 'storage', `Storage refused the upload (HTTP ${xhr.status}).`)));
    xhr.onerror = () => reject(new ApiError(0, 'network', 'The connection to storage was interrupted.'));
    xhr.onabort = () => reject(new DOMException('aborted', 'AbortError'));
    if (signal) {
      if (signal.aborted) return xhr.abort();
      signal.addEventListener('abort', () => xhr.abort(), { once: true });
    }
    xhr.send(body);
  });
}
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export async function beginUpload(episodeId: string, spec: UploadSpec): Promise<UploadTicket> {
  return post<UploadTicket>(`/api/episodes/${episodeId}/uploads`, {
    filename: spec.file.name, kind: spec.kind, content_type: contentTypeOf(spec.file), size_bytes: spec.file.size,
    camera: spec.kind === 'video' ? spec.camera : null, start_offset_s: spec.start_offset_s || 0,
  });
}

/** Send the bytes for a ticket and mark the asset complete. Safe to call again with the same ticket to resume. */
export async function sendUpload(ticket: UploadTicket, file: File, onProgress: (loaded: number, total: number) => void, signal?: AbortSignal): Promise<void> {
  const total = file.size;
  if (ticket.mode === 'single') {
    let lastErr: unknown;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        await putBlob(ticket.url!, file, ticket.headers || {}, (l) => onProgress(l, total), signal);
        lastErr = null;
        break;
      } catch (e) {
        if ((e as Error).name === 'AbortError') throw e;
        lastErr = e;
        await sleep(800 * (attempt + 1));
      }
    }
    if (lastErr) throw lastErr;
  } else {
    const size = ticket.part_size!;
    const count = ticket.part_count!;
    let done = new Set<number>();
    for (let n = 1; n <= count; n++) {
      if (done.has(n)) continue;
      const blob = file.slice((n - 1) * size, Math.min(total, n * size));
      let lastErr: unknown;
      for (let attempt = 0; attempt < 4; attempt++) {
        try {
          // a fresh URL per attempt (they are short-lived); the response also lists parts already stored
          const r = await get<{ url: string; uploaded_parts: number[] }>(`/api/uploads/${ticket.asset_id}/part-url?part_number=${n}`, signal);
          done = new Set(r.uploaded_parts);
          const base = [...done].filter((p) => p !== n).reduce((a, p) => a + (p === count ? total - (count - 1) * size : size), 0);
          if (done.has(n) && attempt === 0) {
            onProgress(base + blob.size, total);
            lastErr = null;
            break;
          }
          await putBlob(r.url, blob, {}, (l) => onProgress(Math.min(total, base + l), total), signal);
          done.add(n);
          lastErr = null;
          break;
        } catch (e) {
          if ((e as Error).name === 'AbortError') throw e;
          lastErr = e;
          if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.code !== 'storage') break; // the API said no: do not hammer
          await sleep(1000 * (attempt + 1));
        }
      }
      if (lastErr) throw lastErr;
    }
  }
  await post(`/api/uploads/${ticket.asset_id}/complete`);
  onProgress(total, total);
}

// ---- tickets survive a reload so an interrupted multipart upload can be resumed by picking the same file again
const key = (episodeId: string, file: File, camera?: string | null) => `das.upload.${episodeId}.${camera || '-'}.${file.name}.${file.size}`;
export function rememberTicket(episodeId: string, spec: UploadSpec, t: UploadTicket) {
  try {
    localStorage.setItem(key(episodeId, spec.file, spec.camera), JSON.stringify(t));
  } catch {
    /* optional */
  }
}
export function recallTicket(episodeId: string, spec: UploadSpec): UploadTicket | null {
  try {
    const raw = localStorage.getItem(key(episodeId, spec.file, spec.camera));
    return raw ? (JSON.parse(raw) as UploadTicket) : null;
  } catch {
    return null;
  }
}
export function forgetTicket(episodeId: string, spec: UploadSpec) {
  try {
    localStorage.removeItem(key(episodeId, spec.file, spec.camera));
  } catch {
    /* optional */
  }
}
