// Typed fetch wrapper. Every call is same-origin (`/api/...` is proxied to the FastAPI backend by Next),
// so the HttpOnly session cookie is sent automatically and never touched by client code.
import type { Issue } from './types';

export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown> | null;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details && typeof details === 'object' ? (details as Record<string, unknown>) : null;
  }

  /** Validation issues attached by the server (`details.issues[]`). */
  get issues(): Issue[] {
    const v = this.details?.issues;
    return Array.isArray(v) ? (v as Issue[]) : [];
  }

  /** Extra human-readable lines: details.errors[], details.blockers[].message, details.missing[]. */
  get lines(): string[] {
    const out: string[] = [];
    const d = this.details || {};
    if (Array.isArray(d.errors)) for (const e of d.errors) out.push(typeof e === 'string' ? e : JSON.stringify(e));
    if (Array.isArray(d.blockers)) for (const b of d.blockers as { message?: string }[]) if (b?.message) out.push(b.message);
    if (Array.isArray(d.missing)) out.push(`Missing: ${(d.missing as string[]).join(', ')}`);
    return out;
  }
}

export interface ApiOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  signal?: AbortSignal;
  /** Do not bounce to /login on 401 (used by the auth pages themselves). */
  noAuthRedirect?: boolean;
}

function redirectToLogin() {
  if (typeof window === 'undefined') return;
  const here = window.location.pathname + window.location.search;
  if (window.location.pathname.startsWith('/login') || window.location.pathname.startsWith('/auth/')) return;
  window.location.assign(`/login?next=${encodeURIComponent(here)}`);
}

export async function api<T = unknown>(path: string, opts: ApiOptions = {}): Promise<T> {
  const method = opts.method || 'GET';
  const headers: Record<string, string> = { Accept: 'application/json' };
  let body: string | undefined;
  if (opts.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(opts.body);
  }
  let res: Response;
  try {
    res = await fetch(path, { method, headers, body, credentials: 'same-origin', signal: opts.signal, cache: 'no-store' });
  } catch (e) {
    if ((e as Error)?.name === 'AbortError') throw e;
    throw new ApiError(0, 'network', 'Network error: the server could not be reached. Check your connection and retry.');
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }
  if (!res.ok) {
    const d = (data || {}) as { code?: string; message?: string; details?: unknown; detail?: unknown };
    let message = d.message;
    if (!message && Array.isArray(d.detail)) {
      // FastAPI request-validation errors
      message = (d.detail as { loc?: unknown[]; msg?: string }[]).map((x) => `${(x.loc || []).slice(1).join('.')}: ${x.msg}`).join('; ');
    }
    if (!message) message = res.status >= 500 ? `The API is unavailable (HTTP ${res.status}). Try again shortly.` : `Request failed (HTTP ${res.status}).`;
    const err = new ApiError(res.status, d.code || `http_${res.status}`, message, d.details);
    if (res.status === 401 && !opts.noAuthRedirect) redirectToLogin();
    throw err;
  }
  return data as T;
}

export const get = <T,>(path: string, signal?: AbortSignal) => api<T>(path, { signal });
export const post = <T,>(path: string, body?: unknown) => api<T>(path, { method: 'POST', body: body === undefined ? {} : body });
export const put = <T,>(path: string, body?: unknown) => api<T>(path, { method: 'PUT', body });
export const patch = <T,>(path: string, body?: unknown) => api<T>(path, { method: 'PATCH', body });
export const del = <T,>(path: string) => api<T>(path, { method: 'DELETE' });

export function toApiError(e: unknown): ApiError {
  if (e instanceof ApiError) return e;
  return new ApiError(0, 'client', (e as Error)?.message || 'Unexpected error');
}
