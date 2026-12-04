'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, get, toApiError } from './api';

export interface Loadable<T> {
  data: T | undefined;
  error: ApiError | null;
  loading: boolean;
  /** Re-fetch. Keeps showing the current data while the request is in flight. */
  reload: () => Promise<void>;
  setData: (v: T | undefined) => void;
}

/** GET `path` on mount / when it changes. `pollMs` re-fetches silently while `pollWhile(data)` is true. */
export function useApi<T>(path: string | null, opts: { pollMs?: number; pollWhile?: (d: T) => boolean } = {}): Loadable<T> {
  const [data, setData] = useState<T | undefined>(undefined);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState<boolean>(!!path);
  const seq = useRef(0);
  const pathRef = useRef(path);
  pathRef.current = path;

  const load = useCallback(async (silent: boolean) => {
    const p = pathRef.current;
    if (!p) return;
    const my = ++seq.current;
    if (!silent) setLoading(true);
    try {
      const d = await get<T>(p);
      if (my !== seq.current) return;
      setData(d);
      setError(null);
    } catch (e) {
      if (my !== seq.current) return;
      if (!silent) setError(toApiError(e));
    } finally {
      if (my === seq.current && !silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    setData(undefined);
    setError(null);
    if (path) void load(false);
    else setLoading(false);
    return () => {
      seq.current++;
    };
  }, [path, load]);

  const { pollMs, pollWhile } = opts;
  const should = !!pollMs && data !== undefined && (!pollWhile || pollWhile(data));
  useEffect(() => {
    if (!should || !pollMs) return;
    const t = setInterval(() => {
      if (document.visibilityState === 'visible') void load(true);
    }, pollMs);
    return () => clearInterval(t);
  }, [should, pollMs, load]);

  const reload = useCallback(() => load(data !== undefined), [load, data]);
  return { data, error, loading, reload, setData };
}

/** Wraps a mutation: tracks in-flight state + the last error so buttons can be disabled and errors shown. */
export function useAction<A extends unknown[], R>(fn: (...args: A) => Promise<R>) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const busyRef = useRef(false);
  const run = useCallback(async (...args: A): Promise<R | undefined> => {
    if (busyRef.current) return undefined;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      return await fnRef.current(...args);
    } catch (e) {
      setError(toApiError(e));
      return undefined;
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }, []);
  return { run, busy, error, clearError: () => setError(null) };
}
