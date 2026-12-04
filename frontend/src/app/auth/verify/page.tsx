'use client';
import { useEffect, useState } from 'react';
import Link from 'next/link';
import { ApiError, api, toApiError } from '@/lib/api';
import type { User } from '@/lib/types';

// The token arrives in the URL *fragment* (never sent to any server by the browser) and is only
// exchanged after an explicit click, so mail scanners / link previewers cannot burn the single-use link.
export default function VerifyPage() {
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [user, setUser] = useState<User | null>(null);

  useEffect(() => {
    const m = /(?:^|[#&])token=([^&]+)/.exec(window.location.hash);
    setToken(m ? decodeURIComponent(m[1]) : null);
  }, []);

  async function signIn() {
    if (!token || busy) return;
    setBusy(true);
    setError(null);
    try {
      const r = await api<{ user: User }>('/api/auth/verify', { method: 'POST', body: { token }, noAuthRedirect: true });
      // the link is spent: drop it from the address bar and history
      window.history.replaceState(null, '', window.location.pathname);
      setToken(null);
      setUser(r.user);
      const next = sessionStorage.getItem('das.next');
      sessionStorage.removeItem('das.next');
      window.location.replace(next && next.startsWith('/') && !next.startsWith('//') ? next : '/');
    } catch (e) {
      window.history.replaceState(null, '', window.location.pathname);
      setError(toApiError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-page">
      <div className="auth-card">
        <div className="brand-mark" aria-hidden>◧</div>
        <h1>Confirm sign-in</h1>
        {token === undefined && <p className="muted">Checking link…</p>}
        {user && <div className="note note-ok" role="status">Signed in as {user.email}. Redirecting…</div>}
        {!user && token && !error && (
          <>
            <p className="muted">Click the button to finish signing in on this device. The link works once.</p>
            <button className="btn primary block" onClick={signIn} disabled={busy}>
              {busy ? 'Signing in…' : 'Sign in'}
            </button>
          </>
        )}
        {!user && token === null && !error && (
          <div className="note note-error" role="alert">This page needs a sign-in link. Open the link from your email, or request a new one.</div>
        )}
        {error && <div className="note note-error" role="alert">{error.message}</div>}
        {!user && (token === null || error) && (
          <p><Link className="btn block" href="/login">Request a new link</Link></p>
        )}
      </div>
    </main>
  );
}
