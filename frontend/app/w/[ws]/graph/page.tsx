'use client';

import { useParams } from 'next/navigation';
import { useEffect, useMemo, useState } from 'react';
import GraphCanvas from '@/components/GraphCanvas';
import { toast } from '@/components/Toast';
import { api, GEdge, GNode, post, Subgraph, VIEW_COLORS } from '@/lib/api';

type Hit = { id: string; name: string; class_name: string; score: number };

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

  function merge(sub: Subgraph, replace = false) {
    setNodes((cur) => { const m = new Map((replace ? [] : cur).map((n) => [n.id, n])); sub.nodes.forEach((n) => m.set(n.id, n)); return [...m.values()]; });
    setEdges((cur) => { const m = new Map((replace ? [] : cur).map((e) => [e.id, e])); sub.edges.forEach((e) => m.set(e.id, e)); return [...m.values()]; });
  }

  async function search(e?: React.FormEvent) {
    e?.preventDefault();
    if (!q.trim()) return;
    setHits(await api<Hit[]>(`/workspaces/${ws}/graph/search?q=${encodeURIComponent(q)}`));
  }

  async function expand(id: string, replace = false) {
    const sub = await api<Subgraph>(`/workspaces/${ws}/graph/neighborhood?ids=${id}&depth=1`);
    merge(sub, replace);
    setHighlight([id]);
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
    const sub = await api<Subgraph>(`/workspaces/${ws}/graph/export?format=json&limit=500`);
    merge(sub, true); setHighlight([]);
  }

  async function runNl(e: React.FormEvent) {
    e.preventDefault();
    setMsg('');
    try {
      const r = await post(`/workspaces/${ws}/query`, { question: nl });
      merge(r.result, true);
      setHighlight(r.result.result_ids);
      setMsg(`${r.result.result_ids.length} result(s) · plan: ${JSON.stringify(r.draft)}`);
    } catch (err) { setMsg(String(err)); }
  }

  return (
    <div className="graph-layout">
      <aside className="card">
        <form onSubmit={search} className="row">
          <input placeholder="Find entity…" value={q} onChange={(e) => setQ(e.target.value)} />
          <button>Search</button>
        </form>
        <ul className="hits">
          {hits.map((h) => (
            <li key={h.id} onClick={() => expand(h.id, true)}><b>{h.name}</b> <span className="cls">{h.class_name}</span></li>
          ))}
        </ul>
        <form onSubmit={runNl}>
          <textarea rows={3} placeholder="Ask a structured question, e.g. 'Which regulator regulates HDFC Bank?'" value={nl} onChange={(e) => setNl(e.target.value)} />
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
            catch (e) { toast(String(e), 'err'); }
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
      </aside>
      <section className="card canvas-card">
        {nodes.length === 0 ? <div className="empty">Search for an entity or show the whole graph.</div> : (
          <GraphCanvas nodes={visibleNodes} edges={edges} highlight={highlight} fitSignal={fit}
            onSelectNode={setSel} onSelectEdge={setSel} onExpand={(n) => expand(n.id)} />
        )}
      </section>
    </div>
  );
}

function Inspector({ item, onExpand }: { item: GNode | GEdge; onExpand: (id: string) => void }) {
  const isNode = 'class_name' in item;
  return (
    <div className="inspector">
      {isNode ? (
        <>
          <h4>{item.name} <span className="cls">{item.class_name}</span></h4>
          {item.aliases.length > 0 && <p className="muted">aka {item.aliases.join(', ')}</p>}
          <table><tbody>{Object.entries(item.properties).map(([k, v]) => <tr key={k}><td>{k}</td><td>{String(v)}</td></tr>)}</tbody></table>
          <button className="ghost" onClick={() => onExpand(item.id)}>Expand</button>
        </>
      ) : (
        <h4><span style={{ color: VIEW_COLORS[item.view] }}>{item.relation}</span> <span className="muted">({item.view}, {item.confidence.toFixed(2)})</span></h4>
      )}
      <h5>Provenance</h5>
      {item.sources.map((s, i) => (
        <blockquote key={i}>{s.evidence}<div className="muted small">approved by {s.approved_by} · doc {s.document_id.slice(0, 8)}</div></blockquote>
      ))}
    </div>
  );
}
