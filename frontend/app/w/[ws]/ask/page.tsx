'use client';

import { useParams } from 'next/navigation';
import { useState } from 'react';
import GraphCanvas from '@/components/GraphCanvas';
import { Fact, post, Subgraph } from '@/lib/api';

type Turn = { q: string; answer: string; facts: Fact[]; views: string[]; subgraph: Subgraph; seeds: string[] };

function Cited({ text, facts }: { text: string; facts: Fact[] }) {
  const parts = text.split(/(\[F\d+\])/g);
  return <p className="answer">{parts.map((p, i) => {
    const m = p.match(/^\[(F\d+)\]$/);
    if (!m) return <span key={i}>{p}</span>;
    const f = facts.find((x) => x.id === m[1]);
    return <sup key={i} className="cite" title={f ? `${f.text}\n\n“${f.sources[0]?.evidence ?? ''}”` : ''}>{m[1]}</sup>;
  })}</p>;
}

export default function AskPage() {
  const { ws } = useParams<{ ws: string }>();
  const [q, setQ] = useState('');
  const [turns, setTurns] = useState<Turn[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  async function ask(e: React.FormEvent) {
    e.preventDefault();
    if (!q.trim()) return;
    setBusy(true); setErr('');
    try {
      const r = await post(`/workspaces/${ws}/chat`, { question: q });
      setTurns((t) => [{ q, ...r }, ...t]);
      setQ('');
    } catch (e2) { setErr(String(e2)); } finally { setBusy(false); }
  }

  const last = turns[0];
  return (
    <div className="grid2">
      <section className="card">
        <form onSubmit={ask} className="row">
          <input placeholder="Ask the graph… (answers cite approved facts only)" value={q} onChange={(e) => setQ(e.target.value)} />
          <button disabled={busy}>{busy ? 'Thinking…' : 'Ask'}</button>
        </form>
        {err && <div className="error">{err}</div>}
        {turns.map((t, i) => (
          <div key={i} className="turn">
            <div className="q">{t.q}</div>
            <Cited text={t.answer} facts={t.facts} />
            <details>
              <summary>{t.facts.length} facts · routed via {t.views.join(', ')}</summary>
              <ol className="facts">
                {t.facts.map((f) => <li key={f.id}><b>{f.id}</b> {f.text}{f.sources[0] && <div className="muted small">“{f.sources[0].evidence}”</div>}</li>)}
              </ol>
            </details>
          </div>
        ))}
      </section>
      <section className="card canvas-card">
        {last && last.subgraph.nodes.length ? (
          <GraphCanvas nodes={last.subgraph.nodes} edges={last.subgraph.edges} highlight={last.seeds} />
        ) : <div className="empty">The subgraph used for the latest answer appears here.</div>}
      </section>
    </div>
  );
}
