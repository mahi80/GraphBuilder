'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, Job, notifyChanged, post } from '@/lib/api';

type Src = { name: string; kind: string; workspace: string; product: string; version: string; enabled: boolean;
  chunks: number; gone: number; vector_search: boolean; workspace_exists: boolean };
type Scope = { product: string; version: string; chunks: number; chars: number };
type Est = { by_scope: Scope[]; total_rows: number; unique_chunks: number; unique_chars: number; dedup_saving: number;
  already_extracted: number; est_input_tokens: number; est_output_tokens: number; est_hours: number;
  assumed_tokens_per_s: number; workers: number };
type Ref = { index: string; chunk_id: string; url: string; breadcrumb: string; title: string; product: string; version: string;
  facts: string[]; reasons: string[]; score: number };
type Fact = { id: string; text: string; relation: string; confidence: number; applies_to: string[]; chunks: Ref[] };
type Ctx = { entities: { name: string; class_name: string; score: number }[]; facts: Fact[]; chunks: Ref[]; prompt: string;
  stats: Record<string, any> };

const KIND: Record<string, string> = { azure: 'Azure AI Search', opensearch: 'Amazon OpenSearch', jsonl: 'JSONL export' };
const fmt = (n: number) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)} k` : `${n}`;

export default function SourcesPage() {
  const { ws } = useParams<{ ws: string }>();
  const [srcs, setSrcs] = useState<Src[] | null>(null);
  const [err, setErr] = useState('');
  const [est, setEst] = useState<Est | null>(null);
  const [health, setHealth] = useState<any>(null);
  const [busy, setBusy] = useState('');
  const [q, setQ] = useState('');
  const [scope, setScope] = useState('');
  const [indexSearch, setIndexSearch] = useState(true);
  const [ctx, setCtx] = useState<Ctx | null>(null);
  const [showPrompt, setShowPrompt] = useState(false);

  const load = useCallback(async () => {
    try { setSrcs(await api<Src[]>('/rag/sources')); setErr(''); } catch (e) { setErr(String(e).replace(/^Error: /, '')); setSrcs([]); }
    api<Est>(`/workspaces/${ws}/rag/estimate`).then(setEst).catch(() => {});
  }, [ws]);
  useEffect(() => { load(); api('/health').then(setHealth).catch(() => {}); }, [load]);

  async function waitJob(id: string, jws: string) {
    for (let i = 0; i < 1200; i++) {
      await new Promise((ok) => setTimeout(ok, 1000));
      const j = await api<Job>(`/workspaces/${jws}/jobs/${id}`);
      if (j.status === 'done') return j;
      if (j.status === 'failed') throw new Error(j.error.split('\n')[0]);
    }
    throw new Error('timed out');
  }

  async function sync(s: Src) {
    setBusy(`sync:${s.name}`);
    try {
      const r = await post<{ jobs: { job_id: string; workspace: string }[] }>('/rag/sync', { source: s.name });
      const j = await waitJob(r.jobs[0].job_id, r.jobs[0].workspace);
      const x = j.result;
      toast(`${s.name}: ${fmt(x.seen)} chunks read · ${fmt(x.new_chunks)} new · ${fmt(x.deduplicated)} deduplicated · ${fmt(x.unchanged)} unchanged`);
      await load(); notifyChanged();
    } catch (e) { toast(String(e), 'err'); } finally { setBusy(''); }
  }

  async function extract(body: Record<string, unknown>, label: string) {
    setBusy(label);
    try {
      const r = await post(`/workspaces/${ws}/rag/extract`, body);
      toast(r.chunks ? `Queued extraction for ${fmt(r.chunks)} chunks (${r.jobs} jobs) · workers are running it` : 'Nothing left to extract for that scope', r.chunks ? 'ok' : 'info');
      notifyChanged();
    } catch (e) { toast(String(e), 'err'); } finally { setBusy(''); }
  }

  async function ask(e: React.FormEvent) {
    e.preventDefault();
    if (!q.trim()) return;
    setBusy('ctx');
    const [product, version] = scope ? scope.split('|') : [null, null];
    try {
      setCtx(await post<Ctx>(`/workspaces/${ws}/graph/context`, { question: q, product: product || null, version: version || null,
        index_search: indexSearch, max_chunks: 6, max_facts: 12 }));
    } catch (e2) { toast(String(e2), 'err'); } finally { setBusy(''); }
  }

  const mine = (srcs ?? []).filter((s) => s.workspace === ws);
  const others = (srcs ?? []).filter((s) => s.workspace !== ws);

  return (
    <div className="sources-page">
      <section className="card">
        <div className="toolbar">
          <h3 style={{ margin: 0 }}>🔌 Existing RAG indexes → governed graph</h3>
          <div className="spacer" />
          {health && health.graph_backend !== 'memory' && <span className="pill done">graph store: {health.graph_backend === 'cosmos' ? 'Azure Cosmos DB (Gremlin)' : health.graph_backend}</span>}
        </div>
        <p className="muted small">Indexes your chatbot already uses are read directly (chunk ids, URLs, breadcrumbs, product, version). Their
          embeddings stay where they are. Identical text across versions is extracted once. Configure them in <code>rag-sources.yaml</code>.</p>
        {err && <div className="banner warn-banner">{err}</div>}
        {srcs && srcs.length > 0 && (
          <table className="tbl">
            <thead><tr><th>Index</th><th>Type</th><th>Product</th><th>Version</th><th>Graph (workspace)</th><th>Chunks</th><th>Vector search</th><th /></tr></thead>
            <tbody>
              {[...mine, ...others].map((s) => (
                <tr key={s.name} className={s.workspace === ws ? '' : 'muted'}>
                  <td><b>{s.name}</b></td>
                  <td>{KIND[s.kind] ?? s.kind}</td>
                  <td>{s.product}</td><td>{s.version}</td>
                  <td>{s.workspace === ws ? <b>{s.workspace}</b> : s.workspace}</td>
                  <td>{fmt(s.chunks)}{s.gone ? <span className="muted small"> ({s.gone} gone)</span> : null}</td>
                  <td>{s.vector_search ? '✓ reuses index vectors' : '—'}</td>
                  <td><button className="secondary" disabled={!!busy} onClick={() => sync(s)}>{busy === `sync:${s.name}` ? 'Syncing…' : s.chunks ? 'Re-sync' : 'Sync'}</button></td>
                </tr>))}
            </tbody>
          </table>)}
      </section>

      {est && est.total_rows > 0 && (
        <section className="card">
          <div className="toolbar">
            <h3 style={{ margin: 0 }}>📏 Size &amp; cost before any LLM call</h3>
            <div className="spacer" />
            <button className="secondary" disabled={!!busy} onClick={() => extract({ max_chunks: 200 }, 'pilot')}>Pilot: 200 chunks</button>
            <button disabled={!!busy} onClick={() => extract({ latest_only: true }, 'latest')}>{busy === 'latest' ? 'Queuing…' : 'Extract latest versions'}</button>
          </div>
          <div className="est-grid">
            <div><div className="big">{fmt(est.total_rows)}</div><div className="muted small">chunks in the indexes</div></div>
            <div><div className="big">{fmt(est.unique_chunks)}</div><div className="muted small">unique after dedup</div></div>
            <div><div className="big ok">{Math.round(est.dedup_saving * 100)}%</div><div className="muted small">saved by dedup</div></div>
            <div><div className="big">{fmt(est.est_input_tokens + est.est_output_tokens)}</div><div className="muted small">tokens to extract</div></div>
            <div><div className="big">{est.est_hours} h</div><div className="muted small">per worker at {fmt(est.assumed_tokens_per_s)} tok/s</div></div>
            <div><div className="big">{fmt(est.already_extracted)}</div><div className="muted small">already extracted</div></div>
          </div>
          <table className="tbl" style={{ marginTop: 10 }}>
            <thead><tr><th>Product</th><th>Version</th><th>Chunks</th><th>Text</th></tr></thead>
            <tbody>{est.by_scope.map((r) => <tr key={r.product + r.version}><td>{r.product}</td><td>{r.version}</td><td>{fmt(r.chunks)}</td><td>{fmt(r.chars)} chars</td></tr>)}</tbody>
          </table>
        </section>)}

      <section className="card">
        <h3>🤖 Chatbot context tester <span className="muted small">POST /api/workspaces/{ws}/graph/context</span></h3>
        <form onSubmit={ask} className="toolbar">
          <input style={{ flex: 1, minWidth: 320 }} placeholder="Ask what a user would ask your chatbot…" value={q} onChange={(e) => setQ(e.target.value)} />
          <select value={scope} onChange={(e) => setScope(e.target.value)}>
            <option value="">all versions</option>
            {est?.by_scope.map((r) => <option key={r.product + r.version} value={`${r.product}|${r.version}`}>{r.product} {r.version}</option>)}
          </select>
          <label className="small"><input type="checkbox" checked={indexSearch} onChange={(e) => setIndexSearch(e.target.checked)} /> index vector search</label>
          <button disabled={!!busy}>{busy === 'ctx' ? 'Searching…' : 'Get context'}</button>
        </form>
        {ctx && (
          <div className="grid2 ctx-out">
            <div>
              <h4>Verified facts <span className="muted small">({ctx.facts.length})</span></h4>
              {ctx.facts.length === 0 && <p className="muted small">No approved graph facts for this question yet.</p>}
              {ctx.facts.map((f) => (
                <div key={f.id} className="fact-row">
                  <span className="tag">{f.id}</span> {f.text}
                  <div>{f.applies_to.map((a) => <span key={a} className="chip-sm">{a}</span>)}</div>
                </div>))}
            </div>
            <div>
              <h4>Chunks for the prompt <span className="muted small">(index ⨉ graph, fused with RRF)</span></h4>
              {ctx.chunks.map((c) => (
                <div key={c.index + c.chunk_id} className="chunk-row">
                  <div><b>{c.breadcrumb || c.title}</b></div>
                  <div className="muted small">{c.index} : {c.chunk_id} · {c.product} {c.version}{c.facts.length ? ` · supports ${c.facts.join(', ')}` : ''}</div>
                  <div>{c.reasons.map((r) => <span key={r} className={`reason ${r}`}>{r === 'index' ? 'vector/BM25 hit' : r === 'graph' ? 'graph' : r}</span>)}</div>
                </div>))}
              <button className="secondary small-btn" type="button" onClick={() => setShowPrompt(!showPrompt)}>{showPrompt ? 'Hide' : 'Show'} prompt block</button>
              {showPrompt && <pre className="prompt-pre">{ctx.prompt || '(empty)'}</pre>}
            </div>
          </div>)}
      </section>
    </div>
  );
}
