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
  const [sso, setSso] = useState(false);
  const [ssoUrl, setSsoUrl] = useState("/api/auth/oidc/login");
  const safeNext = next.startsWith('/') && !next.startsWith('//') ? next : '/';

  useEffect(() => {
    api<{ mode: string; demo_hint: string | null; sso?: boolean; sso_login?: string }>('/auth/config').then((c) => {
      if ((c.mode === "oidc" || c.mode === "saml") && c.sso) { setSso(true); setSsoUrl(c.sso_login || "/api/auth/oidc/login"); return; }
      if (c.mode !== 'local') router.replace(next);   // no login needed in this mode
      setHint(c.demo_hint);
    }).catch(() => {});
  }, [router, next]);

  if (sso) {
    return (
      <div className="login-wrap">
        <div className="card login">
          <div className="login-brand">⬢ GraphBuilder</div>
          <p className="muted">Sign in with your organization account.</p>
          <a className="button sso-btn" href={`${ssoUrl}?next=${encodeURIComponent(safeNext)}`}>Sign in with SSO</a>
          <p className="muted small">You will be sent to your company sign-in page (Entra ID, Okta, ADFS …) and back.</p>
        </div>
      </div>
    );
  }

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
