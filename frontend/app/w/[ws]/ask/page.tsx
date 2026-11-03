'use client';

import { useParams } from 'next/navigation';
import { useEffect, useState } from 'react';
import GraphCanvas from '@/components/GraphCanvas';
import { api, Fact, post, Subgraph } from '@/lib/api';
import { errMsg } from '@/lib/util';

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
  const [suggest, setSuggest] = useState<string[]>([]);

  // suggested questions built from what is actually in the graph
  useEffect(() => {
    api<Subgraph>(`/workspaces/${ws}/graph/export?format=json&limit=200`).then((g) => {
      const deg: Record<string, number> = {};
      g.edges.forEach((e) => { deg[e.source] = (deg[e.source] ?? 0) + 1; deg[e.target] = (deg[e.target] ?? 0) + 1; });
      const top = [...g.nodes].sort((a, b) => (deg[b.id] ?? 0) - (deg[a.id] ?? 0)).slice(0, 4);
      const qs: string[] = [];
      top.forEach((n) => {
        if (/Institution|Organization|Bank/.test(n.class_name)) qs.push(`Who regulates ${n.name}?`, `What does ${n.name} offer?`);
        else if (/Regulation/.test(n.class_name)) qs.push(`Who issued ${n.name} and who does it apply to?`);
        else qs.push(`Tell me about ${n.name}`);
      });
      setSuggest([...new Set(qs)].slice(0, 5));
    }).catch(() => {});
  }, [ws]);

  async function ask(e?: React.FormEvent, preset?: string) {
    e?.preventDefault();
    const question = preset ?? q;
    if (!question.trim()) return;
    setBusy(true); setErr('');
    try {
      if (preset) setQ(preset);
      const r = await post(`/workspaces/${ws}/chat`, { question });
      setTurns((t) => [{ q: question, ...r }, ...t]);
      setQ('');
    } catch (e2) { setErr(errMsg(e2)); } finally { setBusy(false); }
  }

  const last = turns[0];
  return (
    <div className="grid2">
      <section className="card">
        <form onSubmit={ask} className="row">
          <input aria-label="Question" placeholder="Ask the graph… (answers cite approved facts only)" value={q} onChange={(e) => setQ(e.target.value)} />
          <button disabled={busy}>{busy ? 'Thinking…' : 'Ask'}</button>
        </form>
        {suggest.length > 0 && turns.length === 0 && (
          <div className="chips">
            {suggest.map((s) => <button key={s} className="chip" disabled={busy} onClick={() => ask(undefined, s)}>{s}</button>)}
          </div>
        )}
        {busy && <div className="thinking"><span /><span /><span /> searching the graph and composing a cited answer…</div>}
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
