'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { tabLabel } from '../types';
import { ErrorBox, Loading, Section, StatusPill } from '../ui';

type Step = { id: string; title: string; status: 'done' | 'todo' | 'warn' | 'error'; detail: string; tab: string };
type Setup = { steps: Step[]; done: number; total: number };

const HELP: Record<string, string> = {
  config: 'Tell the app where your Azure AI Search service is and which field names your indexes use.',
  connections: 'Add each search index and press "Test connection" so we know the app can read it.',
  preflight: 'A quick read-only check of each index: are the fields we need there, can we page through it?',
  profile: 'Look at a sample of each index to see what is really in it and how big the graph will get.',
  mapping: 'Choose which index fields become things in the graph (books, chapters, applications, ...).',
  sync: 'Read every index into the graph at least once. Text and vectors stay in the search index; later runs only pick up what changed.',
  graph: 'After a sync the graph fills up. This turns green once it has entities in it.',
  judge: 'Connect Cohere so the app can pick the best answers. Your platform team sets the key in Key Vault.',
  eval: 'Upload a few real questions with the right answers to measure how well search works.',
  schedule: 'Keep everything up to date automatically with a nightly run (or Azure Data Factory).',
  sso: 'Let people sign in with their company account (single sign-on).',
};

export default function SetupTab({ go }: { go: (tab: string) => void }) {
  const [data, setData] = useState<Setup | null>(null);
  const [err, setErr] = useState('');
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try { setData(await api<Setup>('/admin/setup')); setErr(''); } catch (e) { setErr(errMsg(e)); } finally { setLoading(false); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const total = data?.total || data?.steps.length || 0;
  const done = data?.done ?? data?.steps.filter((s) => s.status === 'done').length ?? 0;
  const next = data?.steps.find((s) => s.status !== 'done');

  return (
    <Section title="Setup checklist" help="Work down the list. Each step tells you what is missing and takes you to the place that fixes it."
      right={<button className="ghost small-btn" onClick={load} disabled={loading}>{loading ? 'Refreshing…' : 'Refresh'}</button>}>
      {err && <ErrorBox text={err} onRetry={load} />}
      {!data && !err && <Loading />}
      {data && (
        <>
          <p className="small" style={{ marginBottom: 0 }}><b>{done} of {total} done</b>{next ? <> · next: {next.title}</> : ' · all set'}</p>
          <div className="progress"><div style={{ width: `${total ? (done / total) * 100 : 0}%` }} /></div>
          {data.steps.length === 0 && <p className="empty">No setup steps reported.</p>}
          <ol className="checklist">
            {data.steps.map((s, i) => (
              <li key={s.id} className={next?.id === s.id ? 'next' : ''}>
                <span className="ai-step-num" style={s.status === 'done' ? { background: '#dcfce7', color: 'var(--ok)' } : undefined}>
                  {s.status === 'done' ? '✓' : i + 1}</span>
                <div>
                  <div className="row" style={{ margin: 0 }}><b>{s.title}</b><StatusPill status={s.status} /></div>
                  {s.detail && <div className="small">{s.detail}</div>}
                  <div className="hint">{HELP[s.id] ?? ''}</div>
                </div>
                {s.tab && (
                  <button className={s.status === 'done' ? 'ghost small-btn' : 'small-btn'} onClick={() => go(s.tab)}>
                    {s.status === 'done' ? 'Review' : 'Fix'} in {tabLabel(s.tab)} →</button>)}
              </li>))}
          </ol>
        </>)}
    </Section>
  );
}
