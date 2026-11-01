'use client';

import Link from 'next/link';
import { useParams, usePathname } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import { api, Stats } from '@/lib/api';

const TABS = [
  ['ingest', 'Ingest'], ['review', 'Review'], ['ontology', 'Ontology'],
  ['graph', 'Graph'], ['ask', 'Ask'], ['audit', 'Audit'],
] as const;

export default function WorkspaceLayout({ children }: { children: React.ReactNode }) {
  const { ws } = useParams<{ ws: string }>();
  const path = usePathname();
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState('');

  const refresh = useCallback(async () => {
    try { setStats(await api<Stats>(`/workspaces/${ws}/stats`)); setError(''); } catch (e) { setError(String(e)); }
  }, [ws]);

  useEffect(() => { refresh(); const t = setInterval(refresh, 5000); return () => clearInterval(t); }, [refresh]);

  return (
    <div className="app">
      <header>
        <Link href="/" className="brand">⬢ GraphBuilder</Link>
        <span className="ws-name">{ws}</span>
        <nav>
          {TABS.map(([slug, label]) => (
            <Link key={slug} href={`/w/${ws}/${slug}`} className={path?.endsWith(`/${slug}`) ? 'tab active' : 'tab'}>
              {label}
              {slug === 'review' && stats?.candidates?.pending ? <span className="badge">{stats.candidates.pending}</span> : null}
            </Link>
          ))}
        </nav>
        <div className="spacer" />
        {stats && (
          <div className="stats">
            <span>{stats.graph.nodes} nodes</span><span>{stats.graph.edges} edges</span>
            <span>{stats.documents} docs</span><span>ontology v{stats.ontology.version}</span>
          </div>
        )}
      </header>
      {error && <div className="error">{error}</div>}
      <main>{children}</main>
    </div>
  );
}
