'use client';
import { FormEvent, useEffect, useState } from 'react';
import { ApiError, api, toApiError } from '@/lib/api';
import { ErrorNote } from '@/components/ui';

export default function LoginPage() {
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);

  // Already signed in? Go straight to the app.
  useEffect(() => {
    api('/api/auth/me', { noAuthRedirect: true })
      .then(() => {
        const next = new URLSearchParams(window.location.search).get('next');
        window.location.replace(next && next.startsWith('/') && !next.startsWith('//') ? next : '/');
      })
      .catch(() => undefined);
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const next = new URLSearchParams(window.location.search).get('next');
      if (next && next.startsWith('/') && !next.startsWith('//')) sessionStorage.setItem('das.next', next);
      const r = await api<{ message: string }>('/api/auth/request-link', { method: 'POST', body: { email: email.trim() }, noAuthRedirect: true });
      setMessage(r.message); // always the same generic text: the server never reveals whether the address is known
    } catch (err) {
      setError(toApiError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="auth-page">
      <div className="auth-card">
        <div className="brand-mark" aria-hidden>◧</div>
        <h1>Sign in</h1>
        <p className="muted">Robotics data annotation &amp; QA. Enter your work email and we will send you a single-use sign-in link.</p>
        <form onSubmit={submit}>
          <label className="field">
            <span className="field-label">Email address</span>
            <input type="email" name="email" autoComplete="email" autoFocus required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@company.com" />
          </label>
          <button className="btn primary block" type="submit" disabled={busy || !email.trim()}>
            {busy ? 'Sending…' : 'Email me a sign-in link'}
          </button>
        </form>
        {message && <div className="note note-ok" role="status">{message}</div>}
        <ErrorNote error={error} />
        <p className="fine">No passwords. Access is by invitation; ask your organization admin if you do not receive a link.</p>
      </div>
    </main>
  );
}
