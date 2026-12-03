'use client';

import Link from 'next/link';
import { useParams, usePathname } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast, Toaster } from '@/components/Toast';
import UserMenu from '@/components/UserMenu';
import AdminLink from '@/app/admin/AdminLink';
import { api, Stats } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';

const TABS = [
  ['ingest', 'Ingest'], ['sources', 'AI Search'], ['data', 'Data'], ['review', 'Review'], ['ontology', 'Ontology'],
  ['graph', 'Graph'], ['ask', 'Ask'], ['data/ask', 'Ask data'], ['connectors', 'Connectors'], ['history', 'History'],
  ['duplicates', 'Duplicates'], ['reasoning', 'Rules'], ['monitor', 'Monitor'], ['audit', 'Audit'],
] as const;

/** 1,234 / 51.2k / 1.2M: header counts must stay short at any graph size */
const n = (v: number) => v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e4 ? `${(v / 1e3).toFixed(1)}k` : v.toLocaleString('en-US');

export default function WorkspaceLayout({ children }: { children: React.ReactNode }) {
  const { ws } = useParams<{ ws: string }>();
  const path = usePathname();
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState('');
  const [alertCount, setAlertCount] = useState(0);
  const seenAlerts = useRef<Set<string> | null>(null);

  const refresh = useCallback(async (): Promise<boolean> => {
    let ok = true;
    try { setStats(await api<Stats>(`/workspaces/${ws}/stats`)); setError(''); } catch (e) { setError(errMsg(e)); ok = false; }
    try {
      // build monitor: badge + pop-up for every NEW warning/critical alert
      const r = await api<{ alerts: { id: string; severity: string; title: string; status: string }[] }>(`/workspaces/${ws}/alerts?status=open`);
      const serious = r.alerts.filter((a) => a.severity !== 'info');
      setAlertCount(serious.length);
      if (seenAlerts.current) {
        serious.filter((a) => !seenAlerts.current!.has(a.id)).forEach((a) => toast(`Monitor: ${a.title}`, 'err'));
      }
      seenAlerts.current = new Set(r.alerts.map((a) => a.id));
    } catch { /* monitor unavailable */ }
    return ok;
  }, [ws]);

  useEffect(() => {
    refresh();
    const stop = startPolling(async () => { if (!(await refresh())) throw new Error('stats unavailable'); }, 4000);
    const onChange = () => { refresh(); };
    window.addEventListener('gb-changed', onChange);
    return () => { stop(); window.removeEventListener('gb-changed', onChange); };
  }, [refresh]);

  // guided flow: each step lights up as the workspace progresses
  const steps = stats ? [
    { slug: 'ontology', label: 'Ontology', done: stats.ontology.classes > 0, hint: `${stats.ontology.classes} classes` },
    { slug: 'ingest', label: 'Add documents', done: stats.documents > 0, hint: `${n(stats.documents)} docs` },
    { slug: 'review', label: 'Review facts', done: (stats.candidates.approved ?? 0) > 0, hint: `${stats.candidates.pending ?? 0} pending` },
    { slug: 'graph', label: 'Explore graph', done: stats.graph.nodes > 0, hint: `${n(stats.graph.nodes)} nodes` },
    { slug: 'ask', label: 'Ask questions', done: false, hint: 'cited answers' },
  ] : [];
  const next = steps.find((s) => !s.done);

  return (
    <div className="app">
      <header>
        <Link href="/" className="brand">⬢ OntologyBuilder</Link>
        <span className="ws-name">{ws}</span>
        <nav>
          {TABS.map(([slug, label]) => (
            <Link key={slug} href={`/w/${ws}/${slug}`} className={path?.endsWith(`/${slug}`) && !(slug === 'ask' && path?.endsWith('/data/ask')) ? 'tab active' : 'tab'}>
              {label}
              {slug === 'review' && stats?.candidates?.pending ? <span className="badge pulse">{stats.candidates.pending}</span> : null}
              {slug === 'monitor' && alertCount > 0 ? <span className="badge alert-badge">{alertCount}</span> : null}
            </Link>
          ))}
        </nav>
        <div className="spacer" />
        {stats && (
          <div className="stats">
            <span>{n(stats.graph.nodes)} nodes</span><span>{n(stats.graph.edges)} edges</span>
            <span>{n(stats.documents)} docs</span><span>ontology v{stats.ontology.version}</span>
          </div>
        )}
        <AdminLink />
        <UserMenu />
      </header>
      {steps.length > 0 && (
        <div className="stepper">
          {steps.map((s, i) => (
            <Link key={s.slug} href={`/w/${ws}/${s.slug}`}
              className={`step ${s.done ? 'done' : ''} ${next?.slug === s.slug ? 'next' : ''} ${path?.endsWith(`/${s.slug}`) ? 'here' : ''}`}>
              <span className="dot">{s.done ? '✓' : i + 1}</span>
              <span className="lbl">{s.label}<small>{s.hint}</small></span>
            </Link>
          ))}
        </div>
      )}
      {error && <div className="error">{error}</div>}
      <main>{children}</main>
      <Toaster />
    </div>
  );
}
