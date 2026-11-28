'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { download, fmt, pct, RagSource } from '../types';
import { ErrorBox, FillBar, Loading, Section, StatusPill } from '../ui';

type PfCheck = { name: string; status: 'ok' | 'warn' | 'fail'; detail: string };
type Pf = { source: string; status: 'ok' | 'warn' | 'fail'; total: number | null; product?: string; version?: string; checks: PfCheck[] };
const PF_MARK = { ok: '✓', warn: '!', fail: '✗' };

type Prof = { source: string; workspace: string; product: string; version: string; total: number | null; sampled: number;
  read_rate_per_s: number; fill: Record<string, number>; topics_in_sample: number; chunks_per_topic: number;
  books_in_sample: number; chapters_in_sample: number; per_chunk: Record<string, number>; top_standards: [string, number][];
  encoding_issue_rate: number; shared_text: Record<string, number>; estimate: Record<string, number>; problems: string[]; error: string };
type ProfSummary = { indexes: number; failed: number; chunks: number; nodes: number; edges: number; cosmos_ru_initial: number;
  cosmos_gb: number; indexes_without_metadata: string[]; note: string };
type ProfResp = { summary: ProfSummary; indexes: Prof[] };

// same columns as backend rag/profile.py to_csv, so files from the CLI and the console line up
const COLUMNS = ['source', 'product', 'version', 'total', 'sampled', 'read_rate_per_s', 'chunks_per_topic', 'fill_title',
  'empty_fields', 'standards_per_chunk', 'markup_per_chunk', 'xrefs_per_chunk', 'encoding_issue_rate', 'max_shared_text',
  'est_nodes', 'est_edges', 'est_cosmos_ru', 'est_cosmos_gb', 'est_sync_hours', 'problems'];
const maxShared = (r: Prof) => { const v = Object.values(r.shared_text ?? {}); return v.length ? Math.max(...v) : null; };
function row(r: Prof): (string | number | null | undefined)[] {
  const e = r.estimate ?? {};
  return [r.source, r.product, r.version, r.total, r.sampled, r.read_rate_per_s, r.chunks_per_topic, r.fill?.title,
    Object.entries(r.fill ?? {}).filter(([, v]) => v === 0).map(([k]) => k).join(' '), r.per_chunk?.standards, r.per_chunk?.markup,
    r.per_chunk?.xrefs, r.encoding_issue_rate, maxShared(r), e.nodes, e.edges, e.cosmos_ru_initial, e.cosmos_gb,
    e.sync_hours_one_job, (r.problems ?? []).join(' | ')];
}
const csvCell = (v: unknown) => {
  const s = v == null ? '' : String(v);
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};

export default function ChecksTab() {
  const [srcs, setSrcs] = useState<RagSource[] | null>(null);
  const [err, setErr] = useState('');
  const [pfSel, setPfSel] = useState('');
  const [pf, setPf] = useState<Record<string, Pf>>({});
  const [pfErr, setPfErr] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState('');
  const [scope, setScope] = useState('');
  const [sample, setSample] = useState(1000);
  const [prof, setProf] = useState<ProfResp | null>(null);
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);

  const load = useCallback(async () => {
    try { setSrcs(await api<RagSource[]>('/rag/sources')); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, []);
  useEffect(() => { load(); }, [load]);

  async function preflightOne(name: string) {
    try {
      const r = await api<Pf>(`/rag/preflight?source=${encodeURIComponent(name)}`);
      if (!alive.current) return;
      setPf((m) => ({ ...m, [name]: r })); setPfErr((m) => { const c = { ...m }; delete c[name]; return c; });
    } catch (e) { if (alive.current) setPfErr((m) => ({ ...m, [name]: errMsg(e) })); throw e; }
  }
  async function runPreflight() {
    if (busy || !srcs) return;
    const names = pfSel ? [pfSel] : srcs.map((s) => s.name);
    setBusy('pf');
    let failed = 0;
    for (const n of names) {                       // one at a time: each check reads from the search service
      if (!alive.current) return;
      setBusy(`pf:${n}`);
      try { await preflightOne(n); } catch { failed++; }
    }
    if (!alive.current) return;
    setBusy('');
    if (failed) toast(`${failed} check${failed > 1 ? 's' : ''} could not run: see below`, 'err');
    else toast(`Checked ${names.length} index${names.length > 1 ? 'es' : ''}`);
  }

  async function runProfile() {
    if (busy) return;
    setBusy('prof');
    const q = new URLSearchParams({ sample: String(sample) });
    if (scope.startsWith('ws:')) q.set('workspace', scope.slice(3));
    if (scope.startsWith('src:')) q.set('source', scope.slice(4));
    try { const r = await api<ProfResp>(`/rag/profile?${q}`); if (alive.current) setProf(r); }
    catch (e) { toast(errMsg(e), 'err'); } finally { if (alive.current) setBusy(''); }
  }

  function exportCsv() {
    if (!prof) return;
    const lines = [COLUMNS.join(','), ...prof.indexes.map((r) => row(r).map(csvCell).join(','))];
    download(`index-profile-${new Date().toISOString().slice(0, 10)}.csv`, lines.join('\n') + '\n', 'text/csv');
  }

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!srcs) return <Loading what="Loading indexes" />;
  const workspaces = Array.from(new Set(srcs.map((s) => s.workspace))).sort();
  const pfList = Object.values(pf);
  const s = prof?.summary;

  return (
    <div>
      <Section title="Quick check (preflight)" help="Reads the index definition and a few documents to make sure everything the import needs is there. Nothing is imported.">
        {srcs.length === 0 ? <p className="empty">No indexes yet: add one in Connections.</p> : (
          <div className="toolbar">
            <select aria-label="Index to check" value={pfSel} onChange={(e) => setPfSel(e.target.value)}>
              <option value="">All indexes ({srcs.length})</option>
              {srcs.map((x) => <option key={x.name} value={x.name}>{x.name}</option>)}
            </select>
            <button disabled={!!busy} onClick={runPreflight}>{busy.startsWith('pf') ? `Checking${busy.length > 3 ? ` ${busy.slice(3)}` : ''}…` : 'Run check'}</button>
            {pfList.length > 0 && <span className="small">
              {(['ok', 'warn', 'fail'] as const).map((st) => { const n = pfList.filter((p) => p.status === st).length;
                return n ? <span key={st} style={{ marginRight: 6 }}><StatusPill status={st} text={`${n} ${st === 'ok' ? 'ok' : st === 'warn' ? 'warning' : 'failed'}`} /></span> : null; })}
            </span>}
          </div>)}
        {Object.entries(pfErr).map(([n, m]) => <div key={n} className="preflight pf-fail"><b>✗ {n}</b> <span className="err-small">{m}</span></div>)}
        {pfList.map((r) => (
          <div key={r.source} className={`preflight pf-${r.status}`}>
            <div className="pf-head"><b>{PF_MARK[r.status]} {r.source}</b><StatusPill status={r.status} />
              <span className="muted small">{r.total != null ? `${fmt(r.total)} chunks` : ''}</span>
              <button className="ghost small-btn" onClick={() => setPf((m) => { const c = { ...m }; delete c[r.source]; return c; })}>Close</button></div>
            <ul>{r.checks.map((c, i) => <li key={i} className={`pf-${c.status}`}><span className="pf-mark">{PF_MARK[c.status]}</span><b>{c.name}</b> {c.detail}</li>)}</ul>
          </div>))}
      </Section>

      <Section title="What is in the indexes (profile)" help="Reads a sample of chunks to show how full each field is, how big the graph will be, and any problems. Larger samples are more accurate but slower."
        right={prof && <button className="ghost small-btn" onClick={exportCsv}>Download CSV</button>}>
        <div className="toolbar">
          <select aria-label="Which indexes to profile" value={scope} onChange={(e) => setScope(e.target.value)}>
            <option value="">All enabled indexes</option>
            <optgroup label="One product line (workspace)">{workspaces.map((w) => <option key={w} value={`ws:${w}`}>{w}</option>)}</optgroup>
            <optgroup label="One index">{srcs.map((x) => <option key={x.name} value={`src:${x.name}`}>{x.name}</option>)}</optgroup>
          </select>
          <label className="small">Sample
            <select value={sample} onChange={(e) => setSample(Number(e.target.value))}>
              {[100, 500, 1000, 2000, 5000].map((n) => <option key={n} value={n}>{n} chunks per index</option>)}</select></label>
          <button disabled={!!busy || srcs.length === 0} onClick={runProfile}>{busy === 'prof' ? 'Reading samples…' : 'Run profile'}</button>
        </div>
        {busy === 'prof' && <Loading what="Reading samples (this can take a minute per index)" />}
        {s && (
          <>
            <div className="est-grid" style={{ margin: '10px 0' }}>
              <div><div className="big">{s.indexes}</div><div className="muted small">indexes{s.failed ? ` · ${s.failed} failed` : ''}</div></div>
              <div><div className="big">{fmt(s.chunks)}</div><div className="muted small">chunks in total</div></div>
              <div><div className="big">{fmt(s.nodes)}</div><div className="muted small">estimated graph nodes</div></div>
              <div><div className="big">{fmt(s.edges)}</div><div className="muted small">estimated links</div></div>
              <div><div className="big">{fmt(s.cosmos_ru_initial)}</div><div className="muted small">Cosmos RU for the first load</div></div>
              <div><div className="big">{s.cosmos_gb} GB</div><div className="muted small">Cosmos storage</div></div>
            </div>
            {s.indexes_without_metadata.length > 0 && <div className="banner warn-banner">No metadata in: {s.indexes_without_metadata.join(', ')}.
              Turn on &ldquo;Extract from text&rdquo; in Mapping for these.</div>}
            <p className="hint">{s.note}</p>
            <div style={{ overflowX: 'auto' }}>
              <table className="tbl">
                <thead><tr><th>Index</th><th>Chunks</th><th>Sampled</th><th>Chunks / topic</th><th>Title filled</th><th>Fields filled</th>
                  <th>Per chunk: standards · markup · xrefs</th><th>Encoding issues</th><th>Same text as</th><th>Estimated graph</th><th>Problems</th></tr></thead>
                <tbody>{prof!.indexes.map((r) => (
                  <tr key={r.source}>
                    <td><b>{r.source}</b><div className="muted small">{r.product} {r.version}</div></td>
                    <td>{fmt(r.total)}</td><td>{r.sampled}{r.read_rate_per_s ? <div className="muted small">{fmt(Math.round(r.read_rate_per_s))}/s</div> : null}</td>
                    <td>{r.chunks_per_topic || '—'}</td>
                    <td>{r.fill?.title != null ? <FillBar value={r.fill.title} /> : '—'}</td>
                    <td>{Object.entries(r.fill ?? {}).filter(([k]) => k !== 'title').map(([k, v]) => (
                      <div key={k} className="small"><span className="mono">{k}</span> <FillBar value={v} /></div>))}</td>
                    <td className="small">{r.per_chunk?.standards ?? '—'} · {r.per_chunk?.markup ?? '—'} · {r.per_chunk?.xrefs ?? '—'}</td>
                    <td className={r.encoding_issue_rate > 0.01 ? 'warn' : ''}>{pct(r.encoding_issue_rate, 1)}</td>
                    <td className="small">{Object.entries(r.shared_text ?? {}).map(([k, v]) => <div key={k}>{k}: {pct(v)}</div>)}</td>
                    <td className="small">{r.estimate?.nodes != null ? <>{fmt(r.estimate.nodes)} nodes · {fmt(r.estimate.edges)} links
                      <div className="muted">~{r.estimate.sync_hours_one_job} h to sync · {r.estimate.cosmos_gb} GB</div></> : '—'}</td>
                    <td className="small">{r.error && <div className="err-small">{r.error}</div>}
                      {(r.problems ?? []).map((p) => <div key={p} className="warn">• {p}</div>)}
                      {!r.error && !(r.problems ?? []).length && <span className="ok">none</span>}</td>
                  </tr>))}</tbody>
              </table>
            </div>
          </>)}
      </Section>
    </div>
  );
}
