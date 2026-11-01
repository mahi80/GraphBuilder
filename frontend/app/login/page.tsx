'use client';

import { Suspense, useEffect, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { api, post } from '@/lib/api';

function LoginForm() {
  const router = useRouter();
  const params = useSearchParams();
  const next = params.get('next') || '/';
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [hint, setHint] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api<{ mode: string; demo_hint: string | null }>('/auth/config').then((c) => {
      if (c.mode !== 'local') router.replace(next);   // no login needed in this mode
      setHint(c.demo_hint);
    }).catch(() => {});
  }, [router, next]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError('');
    try {
      await post('/auth/login', { username, password });
      router.replace(next.startsWith('/') ? next : '/');
    } catch (err) {
      setError(String(err).replace('Error: ', ''));
    } finally { setBusy(false); }
  }

  return (
    <div className="login-wrap">
      <form className="card login" onSubmit={submit}>
        <div className="login-brand">⬢ GraphBuilder</div>
        <p className="muted">Sign in to build and explore your knowledge graphs.</p>
        <label>Username<input autoFocus autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} required /></label>
        <label>Password<input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required /></label>
        {error && <div className="error">{error}</div>}
        <button type="submit" disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
        {hint && (
          <button type="button" className="ghost demo-btn" onClick={() => { setUsername('demo'); setPassword('demo'); }}>
            Use demo account <b>({hint})</b>
          </button>
        )}
      </form>
    </div>
  );
}

export default function LoginPage() {
  return <Suspense><LoginForm /></Suspense>;
}
