'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { toast } from '@/components/Toast';
import { api, Job, notifyChanged, post } from '@/lib/api';
import { errMsg } from '@/lib/util';

type Src = { name: string; kind: string; workspace: string; product: string; version: string; enabled: boolean;
  chunks: number; gone: number; vector_search: boolean; workspace_exists: boolean;
  metadata: { fields: string[]; classes: string[]; relations: string[]; review: boolean } | null };
type Scope = { product: string; version: string; chunks: number; chars: number };
type Est = { by_scope: Scope[]; total_rows: number; unique_chunks: number; unique_chars: number; dedup_saving: number;
  already_extracted: number; est_input_tokens: number; est_output_tokens: number; est_hours: number;
  assumed_tokens_per_s: number; workers: number };
type Ref = { index: string; chunk_id: string; url: string; breadcrumb: string; title: string; product: string; version: string;
  facts: string[]; reasons: string[]; score: number };
type Fact = { id: string; text: string; relation: string; confidence: number; applies_to: string[]; chunks: Ref[] };
type Ctx = { entities: { name: string; class_name: string; score: number }[]; facts: Fact[]; chunks: Ref[]; prompt: string;
  stats: Record<string, any> };

type RRes = { rank: number; score: number; reasons: string[]; index: string; product: string; version: string;
  parent_id: string; chunk_ids: string[]; hit_chunk_ids: string[]; breadcrumb: string; title: string; url: string;
  text: string; facts: string[]; fused_score: number; rerank_score: number | null };
type Cmp = { candidates: number; in_results: number; avg_rerank: number | null };
type RResp = { scope: { targets: { index: string; product: string; version: string }[]; notes: string[];
  ambiguous: boolean; candidates: string[] }; results: RRes[]; stats: { notes: string[]; ms: Record<string, number>; rerank?: string;
  compare?: Record<string, Cmp> };
  coverage?: { answerable: 'yes' | 'partial' | 'no'; reason: string; missing_terms: string[] } };

type Stats = { graph: { nodes: number; edges: number }; candidates: Record<string, number> };
type Progress = { jobs: Record<string, number>; candidates: Record<string, number>; auto_approved: number };
type StepState = 'done' | 'active' | 'todo';
type PfCheck = { name: string; status: 'ok' | 'warn' | 'fail'; detail: string };
type Pf = { source: string; status: 'ok' | 'warn' | 'fail'; total: number | null; checks: PfCheck[];
  preview: { entities?: Record<string, string[]>; entity_counts?: Record<string, number>; relations?: string[] } };
const PF_MARK = { ok: '✓', warn: '!', fail: '✗' };
type Live = { seen: number; total?: number; new_chunks: number; deduplicated: number; unchanged: number; rate_per_s?: number;
  eta_s?: number; metadata_entities?: number; metadata_relations?: number };
class Cancelled extends Error {}
const sleep = (ms: number, signal: AbortSignal) => new Promise<void>((ok, fail) => {
  if (signal.aborted) { fail(new Cancelled('cancelled')); return; }
  const t = setTimeout(() => { signal.removeEventListener('abort', onAbort); ok(); }, ms);
  const onAbort = () => { clearTimeout(t); fail(new Cancelled('cancelled')); };
  signal.addEventListener('abort', onAbort, { once: true });
});
const dur = (s: number) => s < 90 ? `${Math.max(1, Math.round(s))} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`;

function Step({ n, title, state, summary, children }: { n: number; title: string; state: StepState; summary: React.ReactNode;
  children: React.ReactNode }) {
  return (
    <section className={`card ai-step ${state}`}>
      <div className="ai-step-head">
        <span className="ai-step-num">{state === 'done' ? '✓' : n}</span>
        <h3>{title}</h3>
        <span className="ai-step-sum">{summary}</span>
      </div>
      {children}
    </section>
  );
}

function LiveCell({ l }: { l: Live }) {
  const pct = l.total ? Math.min(100, (l.seen / l.total) * 100) : 0;
  return (
    <div className="live-cell">
      {l.total ? <div className="progress slim"><div style={{ width: `${pct}%` }} /></div> : null}
      <div className="small"><b>{fmt(l.seen)}</b>{l.total ? ` of ${fmt(l.total)}` : ''} read
        {l.rate_per_s ? ` · ${fmt(Math.round(l.rate_per_s))}/s` : ''}{l.eta_s ? ` · ~${dur(l.eta_s)} left` : ''}</div>
      <div className="muted small">{fmt(l.new_chunks)} new · {fmt(l.deduplicated)} dedup · {fmt(l.unchanged)} unchanged
        {l.metadata_entities !== undefined ? ` · graph +${fmt(l.metadata_entities)} entities, +${fmt(l.metadata_relations ?? 0)} relations` : ''}</div>
    </div>
  );
}

const KIND: Record<string, string> = { azure: 'Azure AI Search', opensearch: 'Amazon OpenSearch', jsonl: 'JSONL export' };
const fmt = (n: number) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)} k` : `${n}`;

export default function AiSearchPage() {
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
  const [stats, setStats] = useState<Stats | null>(null);
  const [prog, setProg] = useState<Progress | null>(null);
  const [live, setLive] = useState<Record<string, Live>>({});
  const [pf, setPf] = useState<Record<string, Pf>>({});
  const [rq, setRq] = useState('');
  const [rprod, setRprod] = useState('');
  const [rver, setRver] = useState('');
  const [rgraph, setRgraph] = useState(true);
  const [rrerank, setRrerank] = useState('');
  const [rres, setRres] = useState<RResp | null>(null);
  const abort = useRef<AbortController | null>(null);            // cancels job pollers on unmount
  const pollers = useRef(new Map<string, Promise<Job>>());       // one poller per job id
  useEffect(() => {
    abort.current = new AbortController();
    return () => { abort.current?.abort(); pollers.current.clear(); };
  }, []);

  async function check(name: string) {
    setBusy(`pf:${name}`);
    try { const r = await api<Pf>(`/rag/preflight?source=${encodeURIComponent(name)}`); setPf((m) => ({ ...m, [name]: r })); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  const load = useCallback(async () => {
    try { setSrcs(await api<Src[]>('/rag/sources')); setErr(''); } catch (e) { setErr(errMsg(e)); setSrcs([]); }
    refresh();
  }, [ws]); // eslint-disable-line react-hooks/exhaustive-deps
  const refresh = useCallback(() => {
    api<Est>(`/workspaces/${ws}/rag/estimate`).then(setEst).catch(() => {});
    api<Stats>(`/workspaces/${ws}/stats`).then(setStats).catch(() => {});
    api<Progress>(`/workspaces/${ws}/progress`).then(setProg).catch(() => {});
  }, [ws]);
  useEffect(() => { load(); api('/health').then(setHealth).catch(() => {}); }, [load]);
  // a sync started earlier (another tab, or before a reload) keeps running on the workers: pick its progress back up
  useEffect(() => {
    let stop = false;
    api<Job[]>(`/workspaces/${ws}/jobs`).then(async (js) => {
      const j = js.find((x) => x.kind === 'rag_sync' && (x.status === 'running' || x.status === 'queued') && x.params?.source);
      if (!j || stop) return;
      const name = String(j.params?.source);
      setBusy(`sync:${name}`);
      try {
        await waitJob(j.id, ws, (jj) => { if (!stop && jj.result?.live) setLive((m) => ({ ...m, [name]: jj.result as Live })); });
        if (!stop) { toast(`${name}: sync finished`); load(); }
      } catch (e) { if (!stop && !(e instanceof Cancelled)) toast(errMsg(e), 'err'); } finally {
        if (!stop) { setBusy(''); setLive((m) => { const c = { ...m }; delete c[name]; return c; }); }
      }
    }).catch(() => {});
    return () => { stop = true; };
  }, [ws]); // eslint-disable-line react-hooks/exhaustive-deps
  const running = (prog?.jobs.queued ?? 0) + (prog?.jobs.running ?? 0);
  useEffect(() => {                       // live progress while extraction jobs are queued or running
    if (!running) return;
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, [running, refresh]);

  function waitJob(id: string, jws: string, onTick?: (j: Job) => void): Promise<Job> {
    const existing = pollers.current.get(id);
    if (existing) return existing;
    const signal = (abort.current ??= new AbortController()).signal;
    // a 10 GB index can take hours: poll every 2 s with no deadline (the job runs on the workers regardless);
    // transient errors back off up to 60 s instead of aborting the wait
    const p = (async () => {
      let delay = 2000, failures = 0;
      for (;;) {
        await sleep(delay, signal);
        let j: Job;
        try { j = await api<Job>(`/workspaces/${jws}/jobs/${id}`); }
        catch (e) {
          if (signal.aborted) throw new Cancelled('cancelled');
          if (++failures >= 30) throw e;
          delay = Math.min(delay * 2, 60000);
          continue;
        }
        failures = 0; delay = 2000;
        if (j.status === 'done') return j;
        if (j.status === 'failed') throw new Error(j.error.split('\n')[0]);
        if (!signal.aborted) onTick?.(j);
      }
    })().finally(() => pollers.current.delete(id));
    pollers.current.set(id, p);
    return p;
  }

  async function sync(s: Src) {
    setBusy(`sync:${s.name}`);
    try {
      const r = await post<{ jobs: { job_id: string; workspace: string }[] }>('/rag/sync', { source: s.name });
      const j = await waitJob(r.jobs[0].job_id, r.jobs[0].workspace, (jj) => {
        if (jj.result?.live) setLive((m) => ({ ...m, [s.name]: jj.result as Live }));
      });
      const x = j.result;
      const meta = x.metadata_entities !== undefined ? ` · metadata: ${fmt(x.metadata_entities)} entities, ${fmt(x.metadata_relations)} relations` : '';
      toast(`${s.name}: ${fmt(x.seen)} chunks read · ${fmt(x.new_chunks)} new · ${fmt(x.deduplicated)} deduplicated · ${fmt(x.unchanged)} unchanged${meta}`);
      await load(); notifyChanged();
    } catch (e) { if (!(e instanceof Cancelled)) toast(errMsg(e), 'err'); } finally {
      setBusy(''); setLive((m) => { const c = { ...m }; delete c[s.name]; return c; });
    }
  }

  async function syncAll() {
    for (const s of mine) { if (abort.current?.signal.aborted) break; await sync(s); }    // one index at a time: each sync pages through the whole index
  }

  async function pushEntities() {
    setBusy('push');
    try {
      const r = await post<{ job_id: string }>(`/workspaces/${ws}/rag/index-entities`, {});
      const j = await waitJob(r.job_id, ws);
      toast(`Pushed ${fmt(j.result?.pushed ?? j.result?.entities ?? 0)} entities to the Azure AI Search entity index`);
    } catch (e) { if (!(e instanceof Cancelled)) toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function extract(body: Record<string, unknown>, label: string) {
    setBusy(label);
    try {
      const r = await post(`/workspaces/${ws}/rag/extract`, body);
      toast(r.chunks ? `Queued extraction for ${fmt(r.chunks)} chunks (${r.jobs} jobs) · workers are running it` : 'Nothing left to extract for that scope', r.chunks ? 'ok' : 'info');
      notifyChanged(); refresh();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function ask(e: React.FormEvent) {
    e.preventDefault();
    if (!q.trim()) return;
    setBusy('ctx');
    const [product, version] = scope ? scope.split('|') : [null, null];
    try {
      setCtx(await post<Ctx>(`/workspaces/${ws}/graph/context`, { question: q, product: product || null, version: version || null,
        index_search: indexSearch, max_chunks: 6, max_facts: 12 }));
    } catch (e2) { toast(errMsg(e2), 'err'); } finally { setBusy(''); }
  }

  async function doRetrieve(e: React.FormEvent) {
    e.preventDefault();
    if (!rq.trim()) return;
    setBusy('ret');
    try {
      setRres(await post<RResp>('/rag/retrieve', { question: rq, product: rprod || null, version: rver || null,
        use_graph: rgraph, k: 8, rerank: rrerank || null }));
    } catch (e2) { toast(errMsg(e2), 'err'); } finally { setBusy(''); }
  }

  const products = Array.from(new Set((srcs ?? []).map((s) => s.product).filter(Boolean))).sort();
  const versions = (srcs ?? []).filter((s) => s.product === rprod).map((s) => s.version).filter(Boolean);

  const mine = (srcs ?? []).filter((s) => s.workspace === ws);
  const others = (srcs ?? []).filter((s) => s.workspace !== ws);

  const synced = mine.filter((x) => x.chunks > 0).length;
  const extracted = est?.already_extracted ?? 0;
  const unique = est?.unique_chunks ?? 0;
  const pct = unique ? Math.min(100, Math.round((extracted / unique) * 100)) : 0;
  const pending = stats?.candidates.pending ?? 0;
  const approved = stats?.candidates.approved ?? 0;
  const nodes = stats?.graph.nodes ?? 0;
  const st1: StepState = mine.length ? 'done' : 'active';
  const st2: StepState = !mine.length ? 'todo' : synced === mine.length ? 'done' : 'active';
  const st3: StepState = !synced ? 'todo' : extracted >= unique && unique > 0 && !running && !pending ? 'done' : 'active';
  const st4: StepState = nodes ? 'active' : 'todo';
  const storeName = health?.graph_backend === 'cosmos' ? 'Azure Cosmos DB (Gremlin)' : health?.graph_backend === 'gremlin'
    ? 'Gremlin / Neptune' : health?.graph_backend ?? '';

  return (
    <div className="sources-page">
      <p className="muted small page-intro">Turn the Azure AI Search / OpenSearch indexes your chatbot already uses into a governed graph,
        then hand the chatbot verified facts plus better chunks. Chunk ids, URLs, breadcrumbs, product and version come along;
        the index&apos;s embeddings stay where they are.</p>
      {err && <div className="banner warn-banner">{err}</div>}

      <Step n={1} title="Connect indexes" state={st1}
        summary={mine.length ? `${mine.length} index${mine.length > 1 ? 'es' : ''} → this graph` : 'none yet'}>
        {srcs && srcs.length === 0 && !err && (
          <div className="howto">
            <p>No indexes configured. Add them to <code>rag-sources.yaml</code> (one entry per index, with its product and version)
              and point <code>GB_RAG_SOURCES_FILE</code> at it; secrets go in Key Vault / Secrets Manager, never in the file.</p>
            <pre>{`endpoint: https://<search-service>.search.windows.net
order_by: chunk_id
indexes:
  - index: tc-2412
    product: PDM
    version: "2412"
    workspace: ${ws}`}</pre>
            <p className="muted small">Full checklist: <code>docs/deploy/onboard-index.md</code></p>
          </div>)}
        {srcs && srcs.length > 0 && (
          <table className="tbl">
            <thead><tr><th>Index</th><th>Type</th><th>Product</th><th>Version</th><th>Graph (workspace)</th><th>Vector search</th><th>Metadata → graph</th><th /></tr></thead>
            <tbody>
              {[...mine, ...others].map((x) => (
                <tr key={x.name} className={x.workspace === ws ? '' : 'muted'}>
                  <td><b>{x.name}</b></td><td>{KIND[x.kind] ?? x.kind}</td><td>{x.product}</td><td>{x.version}</td>
                  <td>{x.workspace === ws ? <b>{x.workspace}</b> : x.workspace}</td>
                  <td>{x.vector_search ? '✓ reuses index vectors' : '—'}</td>
                  <td>{x.metadata ? <span title={`fields: ${x.metadata.fields.join(', ')}\nrelations: ${x.metadata.relations.join(', ')}`}>
                    ✓ {x.metadata.classes.join(', ')}{x.metadata.review ? ' (review)' : ''}</span> : '—'}</td>
                  <td><button className="secondary" disabled={!!busy} title="Read the index definition and a few documents; nothing is imported"
                    onClick={() => check(x.name)}>{busy === `pf:${x.name}` ? 'Checking…' : pf[x.name] ? `${PF_MARK[pf[x.name].status]} Re-check` : 'Check'}</button></td>
                </tr>))}
            </tbody>
          </table>)}
        {Object.values(pf).map((r) => (
          <div key={r.source} className={`preflight pf-${r.status}`}>
            <div className="pf-head"><b>{PF_MARK[r.status]} {r.source}</b>
              <span className="muted small">{r.total != null ? `${fmt(r.total)} chunks · ` : ''}preflight reads only; nothing was imported</span>
              <button className="ghost small-btn" onClick={() => setPf((m) => { const c = { ...m }; delete c[r.source]; return c; })}>Close</button></div>
            <ul>{r.checks.map((c, i) => <li key={i} className={`pf-${c.status}`}><span className="pf-mark">{PF_MARK[c.status]}</span><b>{c.name}</b> {c.detail}</li>)}</ul>
            {r.preview.entity_counts && (
              <div className="small"><b>Graph preview from {r.checks.find((c) => c.name === 'access')?.detail.match(/\d+/)?.[0] ?? 'a few'} sample documents:</b>{' '}
                {Object.entries(r.preview.entities ?? {}).map(([k, v]) => `${k}: ${v.slice(0, 3).join(', ')}`).join(' · ')}
                {(r.preview.relations ?? []).length > 0 && <div className="muted">{(r.preview.relations ?? []).slice(0, 3).join(' · ')}</div>}</div>)}
          </div>))}
        {others.length > 0 && mine.length > 0 && <p className="muted small">Greyed rows feed other workspaces (one graph per product line).</p>}
        {srcs && srcs.length > 0 && mine.length === 0 && (
          <p className="small">None of these indexes feed <b>{ws}</b> yet. Set <code>workspace: {ws}</code> on an index in <code>rag-sources.yaml</code>
            (guide: <code>docs/deploy/onboard-index.md</code>).</p>)}
      </Step>

      <Step n={2} title="Sync chunks" state={st2}
        summary={(() => {
          const name = busy.startsWith('sync:') ? busy.slice(5) : '';
          const l = name ? live[name] : undefined;
          if (l) return `syncing ${name}: ${l.total ? `${Math.floor((l.seen / l.total) * 100)}%` : fmt(l.seen)}${l.eta_s ? ` · ~${dur(l.eta_s)} left` : ''}`;
          return mine.length ? `${synced} of ${mine.length} synced · ${fmt(est?.total_rows ?? 0)} chunks` : '';
        })()}>
        {mine.length > 0 && (
          <>
            <div className="toolbar">
              <p className="muted small" style={{ margin: 0 }}>Reads every chunk (paged, resumable). Re-sync picks up new, changed and deleted chunks; identical text across versions is stored once.</p>
              <div className="spacer" />
              <button disabled={!!busy} onClick={syncAll}>{busy.startsWith('sync:') ? `Syncing ${busy.slice(5)}…` : synced ? 'Re-sync all' : 'Sync all'}</button>
            </div>
            <table className="tbl">
              <thead><tr><th>Index</th><th>Product · version</th><th>Chunks</th><th /></tr></thead>
              <tbody>
                {mine.map((x) => (
                  <tr key={x.name}>
                    <td><b>{x.name}</b></td><td>{x.product} {x.version}</td>
                    <td>{live[x.name] ? <LiveCell l={live[x.name]} /> : <>
                      {x.chunks ? fmt(x.chunks) : <span className="muted">not synced</span>}{x.gone ? <span className="muted small"> ({x.gone} removed from index)</span> : null}</>}
                      {busy === `sync:${x.name}` && !live[x.name] && <span className="muted small"> · starting…</span>}</td>
                    <td><button className="secondary" disabled={!!busy} onClick={() => sync(x)}>{busy === `sync:${x.name}` ? 'Syncing…' : x.chunks ? 'Re-sync' : 'Sync'}</button></td>
                  </tr>))}
              </tbody>
            </table>
          </>)}
      </Step>

      <Step n={3} title="Build the graph" state={st3}
        summary={unique ? `${pct}% extracted · ${fmt(pending)} to review · ${fmt(approved)} approved` : ''}>
        {est && est.total_rows > 0 && (
          <>
            <div className="toolbar">
              <p className="muted small" style={{ margin: 0 }}>The LLM reads each unique chunk once and proposes facts that fit the ontology. Start with a pilot to check quality and cost.</p>
              <div className="spacer" />
              <button className="secondary" disabled={!!busy} onClick={() => extract({ max_chunks: 200 }, 'pilot')}>Pilot: 200 chunks</button>
              <button disabled={!!busy} onClick={() => extract({ latest_only: true }, 'latest')}>{busy === 'latest' ? 'Queuing…' : 'Extract latest versions'}</button>
              <button className="secondary" disabled={!!busy} onClick={() => extract({ latest_only: false }, 'all')}>All versions</button>
            </div>
            <div className="progress"><div style={{ width: `${pct}%` }} /></div>
            <p className="small">{fmt(extracted)} of {fmt(unique)} unique chunks extracted{running ? <> · <b>{running} job(s) running</b> (updates every 5 s)</> : ''}</p>
            <div className="est-grid">
              <div><div className="big">{fmt(est.total_rows)}</div><div className="muted small">chunks in the indexes</div></div>
              <div><div className="big">{fmt(est.unique_chunks)}</div><div className="muted small">unique after dedup</div></div>
              <div><div className="big ok">{Math.round(est.dedup_saving * 100)}%</div><div className="muted small">saved by dedup</div></div>
              <div><div className="big">{fmt(est.est_input_tokens + est.est_output_tokens)}</div><div className="muted small">tokens to extract</div></div>
              <div><div className="big">{est.est_hours} h</div><div className="muted small">per worker at {fmt(est.assumed_tokens_per_s)} tok/s</div></div>
              <div><div className="big">{fmt(pending)}</div><div className="muted small">facts waiting for review{prog?.auto_approved ? ` · ${fmt(prog.auto_approved)} auto-approved` : ''}</div></div>
            </div>
            <div className="toolbar" style={{ marginTop: 10 }}>
              <details><summary className="small">Chunks per product / version</summary>
                <table className="tbl"><thead><tr><th>Product</th><th>Version</th><th>Chunks</th><th>Text</th></tr></thead>
                  <tbody>{est.by_scope.map((r) => <tr key={r.product + r.version}><td>{r.product}</td><td>{r.version}</td><td>{fmt(r.chunks)}</td><td>{fmt(r.chars)} chars</td></tr>)}</tbody>
                </table></details>
              <div className="spacer" />
              {pending > 0 && <Link className="button" href={`/w/${ws}/review`}>Review {fmt(pending)} facts →</Link>}
            </div>
          </>)}
      </Step>

      <Step n={4} title="Push & test retrieval" state={st4}
        summary={nodes ? `${fmt(nodes)} entities · ${fmt(stats?.graph.edges ?? 0)} relations in ${storeName}` : 'approve facts first'}>
        <div className="toolbar">
          <p className="muted small" style={{ margin: 0 }}>Approved facts are written to the graph store as they&apos;re approved.
            {health?.entity_search === 'azure_search' ? ' Entity search runs in Azure AI Search: push after big review rounds.' : ''}</p>
          <div className="spacer" />
          {storeName && <span className="pill done">graph store: {storeName}</span>}
          {health?.entity_search === 'azure_search' && (
            <button className="secondary" disabled={!!busy || !nodes} onClick={pushEntities}>{busy === 'push' ? 'Pushing…' : 'Push entities to AI Search'}</button>)}
          <Link className="button ghost" href={`/w/${ws}/graph`}>Open graph</Link>
        </div>
        <h4>🔎 Retrieval tester <span className="muted small">POST /api/rag/retrieve: best-matching chunks, no generation</span></h4>
        <form onSubmit={doRetrieve} className="toolbar">
          <input style={{ flex: 1, minWidth: 320 }} aria-label="Retrieval question" placeholder="Ask what a user would ask, e.g. how do I create a hole in CAD Lite 2027" value={rq} onChange={(e) => setRq(e.target.value)} />
          <select value={rprod} onChange={(e) => { setRprod(e.target.value); setRver(''); }}>
            <option value="">product: detect</option>
            {products.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
          <select value={rver} onChange={(e) => setRver(e.target.value)} disabled={!rprod}>
            <option value="">version: {rprod ? 'latest / detect' : 'detect'}</option>
            {versions.map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
          <label className="small"><input type="checkbox" checked={rgraph} onChange={(e) => setRgraph(e.target.checked)} /> fuse graph</label>
          <select value={rrerank} onChange={(e) => setRrerank(e.target.value)} title="final judge over index + graph chunks">
            <option value="">rerank: default</option>
            <option value="off">rerank: off</option>
            <option value="semantic">rerank: Azure semantic</option>
            <option value="cohere">rerank: Cohere</option>
          </select>
          <button disabled={!!busy}>{busy === 'ret' ? 'Retrieving…' : 'Retrieve'}</button>
        </form>
        {rres && (
          <div className="ret-out">
            <p className="small">
              {rres.scope.targets.length
                ? <>Searched {rres.scope.targets.map((x) => <span key={x.index} className="chip-sm">{x.product} {x.version} · {x.index}</span>)}</>
                : <b>Choose a product: {rres.scope.candidates.join(', ')}</b>}
              {' '}<span className="muted">{rres.results.length} results · {rres.stats.ms?.total ?? 0} ms</span>
            </p>
            {rres.coverage && rres.coverage.answerable !== 'yes' && (
              <p className={`pill ${rres.coverage.answerable === "no" ? "failed" : "warn"}`} role="status">
                {rres.coverage.answerable === 'no' ? 'Not covered by the documentation' : 'Partly covered'}: {rres.coverage.reason}
              </p>)}
            {[...rres.scope.notes, ...(rres.stats.notes ?? [])].map((n) => <p key={n} className="muted small">note: {n}</p>)}
            {rres.stats.compare && (
              <table className="tbl cmp-tbl"><thead><tr><th>Source</th><th>Candidates</th><th>In results</th>
                <th>Avg rerank{rres.stats.rerank && rres.stats.rerank !== 'off' ? ` (${rres.stats.rerank})` : ''}</th></tr></thead>
                <tbody>{Object.entries(rres.stats.compare).map(([k, v]) => (
                  <tr key={k}><td>{k === 'index_only' ? 'Azure index only' : k === 'graph_only' ? 'graph only' : 'both'}</td>
                    <td>{v.candidates}</td><td>{v.in_results}</td><td>{v.avg_rerank ?? '—'}</td></tr>))}</tbody></table>)}
            {rres.results.map((r) => (
              <div key={r.index + r.parent_id + r.rank} className="ret-row">
                <div className="ret-head">
                  <span className="tag">{r.rank}</span> <b>{r.breadcrumb || r.title}</b>
                  {r.reasons.map((x) => <span key={x} className={`reason ${x}`}>{x === 'index' ? 'vector/BM25 hit' : 'graph'}</span>)}
                  <span className="muted small"> fused {r.fused_score}{r.rerank_score !== null ? ` · rerank ${r.rerank_score}` : ''}</span>
                </div>
                <div className="muted small">{r.product} {r.version} · {r.index} · parent <code>{r.parent_id || '-'}</code> · chunks{' '}
                  {r.chunk_ids.map((c) => <code key={c} className={r.hit_chunk_ids.includes(c) ? 'cid hit' : 'cid'}>{c}</code>)}
                  {r.url && <> · <a href={r.url} target="_blank" rel="noreferrer">source</a></>}</div>
                {r.facts.length > 0 && <div className="small">{r.facts.slice(0, 3).map((f) => <div key={f} className="fact-row">{f}</div>)}</div>}
                {r.text && <details><summary className="small">text ({r.chunk_ids.length} chunk{r.chunk_ids.length > 1 ? 's' : ''})</summary><pre className="prompt-pre">{r.text}</pre></details>}
              </div>))}
          </div>)}

        <details style={{ marginTop: 14 }}><summary><b>Graph context tester</b> <span className="muted small">POST /api/workspaces/{ws}/graph/context (facts + chunk refs)</span></summary>
        <form onSubmit={ask} className="toolbar">
          <input style={{ flex: 1, minWidth: 320 }} aria-label="Chatbot question" placeholder="Ask what a user would ask your chatbot…" value={q} onChange={(e) => setQ(e.target.value)} />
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
        </details>
      </Step>
    </div>
  );
}
