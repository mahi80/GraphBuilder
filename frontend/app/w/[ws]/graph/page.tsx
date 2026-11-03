'use client';

import { useParams } from 'next/navigation';
import { useEffect, useMemo, useState } from 'react';
import GraphCanvas from '@/components/GraphCanvas';
import SigmaCanvas, { SEdge, SNode } from '@/components/SigmaCanvas';
import { toast } from '@/components/Toast';
import { api, GEdge, GNode, post, Subgraph, VIEW_COLORS } from '@/lib/api';
import { errMsg } from '@/lib/util';

type Hit = { id: string; name: string; class_name: string; score: number };
type Overview = { nodes: { class_name: string; label: string; count: number }[];
  edges: { relation: string; source: string; target: string; count: number; view: string }[]; total_nodes: number; total_edges: number };
type Skeleton = { nodes: { id: string; class_name: string; name: string }[]; edges: { source: string; target: string; relation: string }[];
  truncated: boolean };
type Mode = 'explore' | 'overview' | 'large';
const LIMITS = [5000, 20000, 50000, 100000];

export default function GraphPage() {
  const { ws } = useParams<{ ws: string }>();
  const [q, setQ] = useState('');
  const [hits, setHits] = useState<Hit[]>([]);
  const [nodes, setNodes] = useState<GNode[]>([]);
  const [edges, setEdges] = useState<GEdge[]>([]);
  const [highlight, setHighlight] = useState<string[]>([]);
  const [sel, setSel] = useState<GNode | GEdge | null>(null);
  const [nl, setNl] = useState('');
  const [msg, setMsg] = useState('');
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const [fit, setFit] = useState(0);
  const [mode, setMode] = useState<Mode>('explore');
  const [ov, setOv] = useState<Overview | null>(null);
  const [lgClasses, setLgClasses] = useState<Set<string>>(new Set());
  const [lgLimit, setLgLimit] = useState(20000);
  const [lgNeighbors, setLgNeighbors] = useState(false);
  const [sk, setSk] = useState<Skeleton | null>(null);
  const [lgBusy, setLgBusy] = useState(false);
  const [lgFind, setLgFind] = useState('');
  const [focus, setFocus] = useState<string | null>(null);

  useEffect(() => {
    if (mode !== 'explore' && !ov) api<Overview>(`/workspaces/${ws}/graph/overview`).then(setOv).catch((e) => toast(errMsg(e), 'err'));
  }, [mode, ov, ws]);

  const ovNodes = useMemo<SNode[]>(() => (ov?.nodes ?? []).map((n) => ({ id: n.class_name, cls: n.class_name,
    label: `${n.label} (${n.count.toLocaleString()})`, size: 6 + Math.log10(n.count + 1) * 7 })), [ov]);
  const ovEdges = useMemo<SEdge[]>(() => (ov?.edges ?? []).map((e) => ({ id: `${e.source}|${e.relation}|${e.target}`,
    source: e.source, target: e.target, label: `${e.relation} (${e.count.toLocaleString()})`, size: 1 + Math.log10(e.count + 1),
    color: VIEW_COLORS[e.view] })), [ov]);
  const skNodes = useMemo<SNode[]>(() => (sk?.nodes ?? []).map((n) => ({ id: n.id, label: n.name, cls: n.class_name })), [sk]);
  const skEdges = useMemo<SEdge[]>(() => (sk?.edges ?? []).map((e, i) => ({ id: String(i), source: e.source, target: e.target, label: e.relation })), [sk]);

  async function loadLarge(classes = lgClasses) {
    setLgBusy(true); setSel(null); setFocus(null);
    try {
      const q = new URLSearchParams({ classes: [...classes].join(','), limit: String(lgLimit), neighbors: String(lgNeighbors) });
      setSk(await api<Skeleton>(`/workspaces/${ws}/graph/skeleton?${q}`));
    } catch (e) { toast(errMsg(e), 'err'); } finally { setLgBusy(false); }
  }

  async function inspect(id: string) {       // properties + provenance load only for the clicked node
    try { setSel(await api<GNode>(`/workspaces/${ws}/graph/nodes/${encodeURIComponent(id)}`)); } catch (e) { toast(errMsg(e), 'err'); }
  }

  function openInExplore(id: string) { setMode('explore'); expand(id, true); }

  function merge(sub: Subgraph, replace = false) {
    setNodes((cur) => { const m = new Map((replace ? [] : cur).map((n) => [n.id, n])); sub.nodes.forEach((n) => m.set(n.id, n)); return [...m.values()]; });
    setEdges((cur) => { const m = new Map((replace ? [] : cur).map((e) => [e.id, e])); sub.edges.forEach((e) => m.set(e.id, e)); return [...m.values()]; });
  }

  async function search(e?: React.FormEvent) {
    e?.preventDefault();
    if (!q.trim()) return;
    try { setHits(await api<Hit[]>(`/workspaces/${ws}/graph/search?q=${encodeURIComponent(q)}`)); }
    catch (err) { toast(errMsg(err), 'err'); }
  }

  async function expand(id: string, replace = false) {
    try {
      const sub = await api<Subgraph>(`/workspaces/${ws}/graph/neighborhood?ids=${encodeURIComponent(id)}&depth=1`);
      merge(sub, replace);
      setHighlight([id]);
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  // open with the whole graph when it is small enough to read
  useEffect(() => {
    api<Subgraph>(`/workspaces/${ws}/graph/export?format=json&limit=300`).then((g) => {
      if (g.nodes.length && g.nodes.length <= 300) { merge(g, true); }
    }).catch(() => {});
  }, [ws]); // eslint-disable-line react-hooks/exhaustive-deps

  const classes = useMemo(() => {
    const c: Record<string, number> = {};
    nodes.forEach((n) => { c[n.class_name] = (c[n.class_name] ?? 0) + 1; });
    return Object.entries(c).sort((a, b) => b[1] - a[1]);
  }, [nodes]);
  const visibleNodes = useMemo(() => nodes.filter((n) => !hidden.has(n.class_name)), [nodes, hidden]);

  async function loadAll() {
    try {
      const sub = await api<Subgraph>(`/workspaces/${ws}/graph/export?format=json&limit=500`);
      merge(sub, true); setHighlight([]);
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function runNl(e: React.FormEvent) {
    e.preventDefault();
    setMsg('');
    try {
      const r = await post(`/workspaces/${ws}/query`, { question: nl });
      merge(r.result, true);
      setHighlight(r.result.result_ids);
      setMsg(`${r.result.result_ids.length} result(s) · plan: ${JSON.stringify(r.draft)}`);
    } catch (err) { setMsg(errMsg(err)); }
  }

  return (
    <div className="graph-layout">
      <aside className="card">
        <div className="seg" role="tablist">
          {(['explore', 'overview', 'large'] as Mode[]).map((m) => (
            <button key={m} role="tab" aria-selected={mode === m} className={mode === m ? 'on' : ''} onClick={() => { setMode(m); setSel(null); }}>
              {{ explore: 'Explore', overview: 'Overview', large: 'Large view' }[m]}
            </button>
          ))}
        </div>
        {mode === 'overview' && (
          <div className="mode-panel">
            <p className="muted small">One dot per class, sized by entity count; one line per relation type. Works at any graph size.</p>
            {ov && <p><b>{ov.total_nodes.toLocaleString()}</b> entities · <b>{ov.total_edges.toLocaleString()}</b> relations · {ov.nodes.length} classes</p>}
            {ov && ov.edges.some((e) => e.source === e.target) && (
              <p className="muted small">Within a class: {ov.edges.filter((e) => e.source === e.target)
                .map((e) => `${e.source} —${e.relation}→ ${e.target} (${e.count.toLocaleString()})`).join(', ')}</p>
            )}
            <p className="hint">Click a class to open its entities in the large view.</p>
          </div>
        )}
        {mode === 'large' && (
          <div className="mode-panel">
            <p className="muted small">WebGL view for up to 100k nodes. Only names and classes are loaded; click a node for its details.</p>
            <div className="chips">
              {(ov?.nodes ?? []).filter((n) => n.count > 0).sort((a, b) => b.count - a.count).map((n) => (
                <button key={n.class_name} className={lgClasses.has(n.class_name) ? 'chip' : 'chip idle'}
                  onClick={() => setLgClasses((s) => { const x = new Set(s); x.has(n.class_name) ? x.delete(n.class_name) : x.add(n.class_name); return x; })}>
                  {n.class_name} <small>{n.count.toLocaleString()}</small>
                </button>
              ))}
            </div>
            <p className="muted small">{lgClasses.size ? `${lgClasses.size} class(es) selected` : 'No class selected = all classes'}</p>
            <div className="row wrap">
              <select aria-label="Node limit" value={lgLimit} onChange={(e) => setLgLimit(Number(e.target.value))}>
                {LIMITS.map((l) => <option key={l} value={l}>up to {l.toLocaleString()} nodes</option>)}
              </select>
              <label className="check"><input type="checkbox" checked={lgNeighbors} onChange={(e) => setLgNeighbors(e.target.checked)} /> + neighbours</label>
              <button onClick={() => loadLarge()} disabled={lgBusy}>{lgBusy ? 'Loading…' : 'Load'}</button>
            </div>
            {sk && (
              <>
                <p>{sk.nodes.length.toLocaleString()} nodes · {sk.edges.length.toLocaleString()} edges{sk.truncated && <span className="warn"> · limit reached</span>}</p>
                <p className="hint">Hover a node to highlight its neighbours · click it for details.</p>
                <form className="row" onSubmit={(e) => { e.preventDefault();
                  const q = lgFind.trim().toLowerCase(); const hit = sk.nodes.find((n) => n.name.toLowerCase().includes(q));
                  if (hit) { setFocus(hit.id); inspect(hit.id); } else toast('Not in the loaded nodes', 'err'); }}>
                  <input aria-label="Find in view" placeholder="Find in view…" value={lgFind} onChange={(e) => setLgFind(e.target.value)} />
                  <button className="ghost">Find</button>
                </form>
              </>
            )}
          </div>
        )}
        {mode !== 'explore' && sel && 'class_name' in sel && (
          <>
            <Inspector item={sel} onExpand={openInExplore} expandLabel="Open in Explore" />
          </>
        )}
        {mode === 'explore' && <>
        <form onSubmit={search} className="row">
          <input aria-label="Find entity" placeholder="Find entity…" value={q} onChange={(e) => setQ(e.target.value)} />
          <button>Search</button>
        </form>
        <ul className="hits">
          {hits.map((h) => (
            <li key={h.id} role="button" tabIndex={0} onClick={() => expand(h.id, true)}
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); expand(h.id, true); } }}><b>{h.name}</b> <span className="cls">{h.class_name}</span></li>
          ))}
        </ul>
        <form onSubmit={runNl}>
          <textarea rows={3} aria-label="Structured question" placeholder="Ask a structured question, e.g. 'Which regulator regulates HDFC Bank?'" value={nl} onChange={(e) => setNl(e.target.value)} />
          <button disabled={!nl.trim()}>Run query</button>
        </form>
        {msg && <p className="muted small">{msg}</p>}
        <div className="row">
          <button className="ghost" onClick={loadAll}>Show all (500)</button>
          <button className="ghost" onClick={() => setFit((f) => f + 1)}>Fit view</button>
          <button className="ghost" onClick={() => { setNodes([]); setEdges([]); setSel(null); }}>Clear</button>
          <button className="ghost" title="Replay all approved facts into the graph (admin)" onClick={async () => {
            if (!confirm('Rebuild the graph from all approved facts? Safe to run any time.')) return;
            try { await post(`/workspaces/${ws}/graph/rebuild`); toast('Graph rebuild queued; it runs in the background'); }
            catch (e) { toast(errMsg(e), 'err'); }
          }}>Rebuild</button>
        </div>
        {classes.length > 0 && (
          <div className="chips">
            {classes.map(([c, n]) => (
              <button key={c} className={hidden.has(c) ? 'chip off' : 'chip'}
                onClick={() => setHidden((h) => { const x = new Set(h); x.has(c) ? x.delete(c) : x.add(c); return x; })}>
                {c} <small>{n}</small>
              </button>
            ))}
          </div>
        )}
        <div className="legend">
          {Object.entries(VIEW_COLORS).map(([k, c]) => <span key={k}><i style={{ background: c }} />{k}</span>)}
        </div>
        <p className="hint">Click to inspect · double-click a node to expand its neighbours.</p>
        {sel && <Inspector item={sel} onExpand={(id) => expand(id)} />}
        </>}
      </aside>
      <section className="card canvas-card">
        {mode === 'overview' && (ov ? (ov.nodes.length ? <SigmaCanvas variant="overview" nodes={ovNodes} edges={ovEdges}
          onClickNode={(c) => { const s = new Set([c]); setLgClasses(s); setMode('large'); loadLarge(s); }} />
          : <div className="empty">The graph is empty — approve some facts first.</div>) : <div className="empty">Counting…</div>)}
        {mode === 'large' && (sk ? <SigmaCanvas variant="large" nodes={skNodes} edges={skEdges} focus={focus} onClickNode={inspect} />
          : <div className="empty">Pick classes (or none for all) and press Load.</div>)}
        {mode === 'explore' && (nodes.length === 0 ? <div className="empty">Search for an entity or show the whole graph.</div> : (
          <GraphCanvas nodes={visibleNodes} edges={edges} highlight={highlight} fitSignal={fit}
            onSelectNode={setSel} onSelectEdge={setSel} onExpand={(n) => expand(n.id)} />
        ))}
      </section>
    </div>
  );
}

function Inspector({ item, onExpand, expandLabel = 'Expand' }: { item: GNode | GEdge; onExpand: (id: string) => void; expandLabel?: string }) {
  const isNode = 'class_name' in item;
  return (
    <div className="inspector">
      {isNode ? (
        <>
          <h4>{item.name} <span className="cls">{item.class_name}</span></h4>
          {item.aliases.length > 0 && <p className="muted">aka {item.aliases.join(', ')}</p>}
          <table><tbody>{Object.entries(item.properties).map(([k, v]) => <tr key={k}><td>{k}</td><td>{String(v)}</td></tr>)}</tbody></table>
          <button className="ghost" onClick={() => onExpand(item.id)}>{expandLabel}</button>
        </>
      ) : (
        <h4><span style={{ color: VIEW_COLORS[item.view] }}>{item.relation}</span> <span className="muted">({item.view}, {item.confidence.toFixed(2)})</span></h4>
      )}
      {item.sources.length > 0 && <h5>Provenance</h5>}
      {item.sources.map((s, i) => (
        <blockquote key={i}>{s.evidence}<div className="muted small">approved by {s.approved_by} · doc {s.document_id.slice(0, 8)}</div></blockquote>
      ))}
    </div>
  );
}
