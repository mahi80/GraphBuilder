'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, post } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';
import { AdminJob, fmt, RagSource, when } from '../types';
import { ErrorBox, Loading, Section, StatusPill, useConfirm } from '../ui';

type SyncResp = { jobs: { source: string; workspace: string; job_id: string; reused: boolean }[]; job_ids: string };

function Stats({ j }: { j: AdminJob }) {
  const s = j.stats;
  if (!s || s.seen == null) return <span className="muted">—</span>;
  return (
    <div className="small">
      <b>{fmt(s.seen)}</b> read · {fmt(s.new_chunks ?? 0)} new · {fmt(s.changed ?? 0)} changed · {fmt(s.gone ?? 0)} removed
      {(s.metadata_entities != null || s.content_entities != null) && (
        <div className="muted">graph: +{fmt(s.metadata_entities ?? 0)} entities, +{fmt(s.metadata_relations ?? 0)} links
          {s.content_entities != null ? `, +${fmt(s.content_entities)} from text` : ''}{s.xrefs_resolved != null ? `, ${fmt(s.xrefs_resolved)} cross-refs` : ''}</div>)}
    </div>
  );
}

/** Start a sync and report started vs already-running jobs. Shared with the Schedule tab ("Run now"). */
export async function startSync(body: { source?: string; workspace?: string }): Promise<SyncResp> {
  const r = await post<SyncResp>('/rag/sync', body);
  const reused = r.jobs.filter((j) => j.reused).length;
  const started = r.jobs.length - reused;
  toast(`${started} sync${started === 1 ? '' : 's'} started${reused ? ` · ${reused} already running (not started twice)` : ''}`);
  return r;
}

export default function RunsTab() {
  const [srcs, setSrcs] = useState<RagSource[]>([]);
  const [jobs, setJobs] = useState<AdminJob[] | null>(null);
  const [err, setErr] = useState('');
  const [status, setStatus] = useState('');
  const [src, setSrc] = useState('');
  const [ws, setWs] = useState('');
  const [busy, setBusy] = useState('');
  const [last, setLast] = useState<SyncResp | null>(null);
  const { ask, dialog } = useConfirm();
  const statusRef = useRef(status);
  statusRef.current = status;

  const loadJobs = useCallback(async () => {
    const q = new URLSearchParams({ kind: 'rag_sync', limit: '50' });
    if (statusRef.current) q.set('status', statusRef.current);
    try { setJobs(await api<AdminJob[]>(`/admin/jobs?${q}`)); setErr(''); }
    catch (e) { setErr(errMsg(e)); throw e; }
  }, []);

  useEffect(() => {
    api<RagSource[]>('/rag/sources').then((s) => {
      setSrcs(s); setSrc((v) => v || s[0]?.name || ''); setWs((v) => v || s[0]?.workspace || '');
    }).catch((e) => toast(errMsg(e), 'err'));
    const stop = startPolling(loadJobs, 4000);     // backs off on errors, pauses while the tab is hidden
    return stop;
  }, [loadJobs]);
  useEffect(() => { loadJobs().catch(() => {}); }, [status, loadJobs]);

  async function sync(body: { source?: string; workspace?: string }, label: string) {
    if (busy) return;
    setBusy(label);
    try { setLast(await startSync(body)); await loadJobs().catch(() => {}); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function act(j: AdminJob, what: 'retry' | 'cancel') {
    if (busy) return;
    setBusy(`${what}:${j.id}`);
    try {
      await post(`/admin/jobs/${encodeURIComponent(j.id)}/${what}`);
      toast(what === 'retry' ? `${j.source || 'Job'} queued again` : `${j.source || 'Job'} cancelled`);
      await loadJobs().catch(() => {});
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  const workspaces = Array.from(new Set(srcs.map((s) => s.workspace))).sort();
  const active = (jobs ?? []).filter((j) => j.status === 'running' || j.status === 'queued');

  return (
    <div>
      <Section title="Start a sync" help="A sync reads new, changed and removed chunks from the search indexes and updates the graph (text and vectors stay in the index). It runs in the background: you can leave this page.">
        <div className="toolbar">
          <select aria-label="Index to sync" value={src} onChange={(e) => setSrc(e.target.value)} disabled={!srcs.length}>
            {srcs.map((s) => <option key={s.name} value={s.name}>{s.name}{s.enabled ? '' : ' (disabled)'}</option>)}</select>
          <button className="secondary" disabled={!!busy || !src} onClick={() => sync({ source: src }, 'one')}>{busy === 'one' ? 'Starting…' : 'Sync one index'}</button>
        </div>
        <div className="toolbar">
          <select aria-label="Product line (workspace) to sync" value={ws} onChange={(e) => setWs(e.target.value)} disabled={!workspaces.length}>
            {workspaces.map((w) => <option key={w} value={w}>{w}</option>)}</select>
          <button className="secondary" disabled={!!busy || !ws} onClick={() => sync({ workspace: ws }, 'ws')}>{busy === 'ws' ? 'Starting…' : 'Sync a product line (workspace)'}</button>
        </div>
        <div className="toolbar">
          <button disabled={!!busy || !srcs.length} onClick={() => ask(<>Sync <b>every enabled index</b> ({srcs.filter((s) => s.enabled).length})? Each index runs as its own background job.</>,
            () => sync({}, 'all'), { yes: 'Sync everything' })}>{busy === 'all' ? 'Starting…' : 'Sync everything'}</button>
          <span className="hint">Indexes already syncing are not started twice.</span>
        </div>
        {last && (
          <div className="llm-box">
            {last.jobs.map((j) => (
              <div key={j.job_id} className="small">{j.reused ? <span className="pill running">already running</span> : <span className="pill queued">started</span>}{' '}
                <b>{j.source}</b> → {j.workspace} <span className="muted mono">{j.job_id}</span></div>))}
          </div>)}
      </Section>

      <Section title={`Running now${active.length ? ` (${active.length})` : ''}`} help="Updates every few seconds.">
        {!jobs ? <Loading /> : active.length === 0 ? <p className="muted small">Nothing is running.</p> : active.map((j) => (
          <div key={j.id} className="list-row">
            <div className="row" style={{ margin: 0 }}><b>{j.source || '(all indexes)'}</b><span className="muted small">→ {j.workspace}</span>
              <StatusPill status={j.status} /><div className="spacer" />
              {j.status === 'queued' && <button className="ghost small-btn" disabled={!!busy} onClick={() => act(j, 'cancel')}>{busy === `cancel:${j.id}` ? 'Cancelling…' : 'Cancel'}</button>}</div>
            {j.status === 'running' && <div className="progress slim"><div style={{ width: `${Math.round((j.progress || 0) * 100)}%` }} /></div>}
            <div className="row" style={{ margin: 0 }}><Stats j={j} /><div className="spacer" />
              <span className="muted small">{j.status === 'running' && j.progress ? `${Math.round(j.progress * 100)}% · ` : ''}started {when(j.created_at)}</span></div>
          </div>))}
      </Section>

      <Section title="History" help="The last 50 syncs, newest first. Retry a failed one, or cancel one that has not started yet."
        right={<>
          <select aria-label="Filter by status" value={status} onChange={(e) => setStatus(e.target.value)} style={{ width: 'auto' }}>
            <option value="">all statuses</option>
            {['queued', 'running', 'done', 'failed'].map((s) => <option key={s} value={s}>{s}</option>)}</select>
          <button className="ghost small-btn" onClick={() => loadJobs().catch((e) => toast(errMsg(e), 'err'))}>Refresh</button></>}>
        {err && <ErrorBox text={`Could not load the history: ${err} (retrying)`} />}
        {!jobs ? <Loading /> : jobs.length === 0 ? <p className="empty">No syncs yet{status ? ` with status ${status}` : ''}.</p> : (
          <table className="tbl">
            <thead><tr><th>Started</th><th>Index</th><th>Workspace</th><th>Status</th><th>Tries</th><th>Result</th><th /></tr></thead>
            <tbody>{jobs.map((j) => (
              <tr key={j.id}>
                <td className="small">{when(j.created_at)}{j.updated_at && j.updated_at !== j.created_at && <div className="muted">updated {when(j.updated_at)}</div>}</td>
                <td><b>{j.source || '(all)'}</b></td><td>{j.workspace}</td>
                <td><StatusPill status={j.status} />{j.status === 'running' && <div className="small muted">{Math.round((j.progress || 0) * 100)}%</div>}</td>
                <td>{j.attempts}</td>
                <td><Stats j={j} />{j.error && (
                  <details><summary className="err-small">{j.error.split('\n')[0].slice(0, 160)}</summary><pre className="prompt-pre">{j.error}</pre></details>)}</td>
                <td className="row-actions">
                  {j.status === 'failed' && <button className="secondary small-btn" disabled={!!busy} onClick={() => act(j, 'retry')}>{busy === `retry:${j.id}` ? 'Retrying…' : 'Retry'}</button>}
                  {j.status === 'queued' && <button className="ghost small-btn" disabled={!!busy} onClick={() => act(j, 'cancel')}>{busy === `cancel:${j.id}` ? 'Cancelling…' : 'Cancel'}</button>}
                </td>
              </tr>))}</tbody>
          </table>)}
      </Section>
      {dialog}
    </div>
  );
}
