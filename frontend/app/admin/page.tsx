'use client';

import Link from 'next/link';
import { useCallback, useEffect, useState } from 'react';
import { Toaster } from '@/components/Toast';
import UserMenu from '@/components/UserMenu';
import { getMe, Me } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { isTab, TabId, TABS } from './types';
import { ErrorBox, Loading } from './ui';
import SetupTab from './tabs/Setup';
import ConnectionsTab from './tabs/Connections';
import MappingTab from './tabs/Mapping';
import ChecksTab from './tabs/Checks';
import RunsTab from './tabs/Runs';
import EvaluateTab from './tabs/Evaluate';
import ScheduleTab from './tabs/Schedule';
import SettingsTab from './tabs/Settings';

function readTab(): TabId {
  if (typeof window === 'undefined') return 'setup';
  const h = window.location.hash.replace(/^#/, '');
  const q = new URLSearchParams(window.location.search).get('tab') ?? '';
  return isTab(h) ? h : isTab(q) ? q : 'setup';
}

export default function AdminPage() {
  const [me, setMe] = useState<Me | null>(null);
  const [err, setErr] = useState('');
  const [tab, setTab] = useState<TabId>('setup');

  const loadMe = useCallback(() => {
    setErr('');
    getMe().then(setMe).catch((e) => setErr(errMsg(e)));
  }, []);
  useEffect(() => {
    loadMe();
    setTab(readTab());
    const on = () => setTab(readTab());
    window.addEventListener('hashchange', on);
    return () => window.removeEventListener('hashchange', on);
  }, [loadMe]);

  const go = useCallback((t: string) => {
    if (!isTab(t)) return;
    window.location.hash = t;          // hashchange updates the state; history keeps back/forward working
    setTab(t);
    window.scrollTo({ top: 0 });
  }, []);

  const isAdmin = !!me?.roles.includes('admin');

  return (
    <div className="app">
      <header>
        <Link href="/" className="brand">⬢ OntologyBuilder</Link>
        <span className="ws-name">Connections &amp; runs</span>
        {isAdmin && (
          <nav className="admin-tabs" aria-label="Admin sections">
            {TABS.map(([id, label]) => (
              <a key={id} href={`#${id}`} className={tab === id ? 'tab active' : 'tab'} aria-current={tab === id ? 'page' : undefined}
                onClick={(e) => { e.preventDefault(); go(id); }}>{label}</a>
            ))}
          </nav>
        )}
        <div className="spacer" />
        <UserMenu />
      </header>
      <main>
        {err && <ErrorBox text={`Could not check your sign-in: ${err}`} onRetry={loadMe} />}
        {!me && !err && <Loading what="Checking your access" />}
        {me && !isAdmin && (
          <div className="card" style={{ maxWidth: 560, margin: '40px auto', textAlign: 'center' }}>
            <h3>Admins only</h3>
            <p>This page connects search indexes and starts imports for everyone, so it needs the <b>admin</b> role.
              You are signed in as <b>{me.user}</b> ({me.roles.join(', ') || 'no roles'}).</p>
            <p className="muted small">Ask an administrator to add you to the admin group, then sign in again.</p>
            <Link className="button ghost" href="/">Back to workspaces</Link>
          </div>
        )}
        {isAdmin && (
          <>
            {tab === 'setup' && <SetupTab go={go} />}
            {tab === 'connections' && <ConnectionsTab />}
            {tab === 'mapping' && <MappingTab />}
            {tab === 'checks' && <ChecksTab />}
            {tab === 'runs' && <RunsTab />}
            {tab === 'evaluate' && <EvaluateTab />}
            {tab === 'schedule' && <ScheduleTab go={go} />}
            {tab === 'settings' && <SettingsTab />}
          </>
        )}
      </main>
      <Toaster />
    </div>
  );
}
