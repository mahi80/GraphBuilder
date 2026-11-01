'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { api, Candidate, Ontology, patch, post } from '@/lib/api';

function label(c: Candidate) {
  if (c.kind === 'entity') return <><b>{c.payload.name}</b> <span className="cls">{c.payload.class_name}</span></>;
  const p = c.payload;
  return <>{p.source.name} <span className="rel">—{p.relation}→</span> {p.target.name}</>;
}

function Highlight({ text, needle }: { text: string; needle: string }) {
  const idx = needle ? text.toLowerCase().indexOf(needle.toLowerCase().replace(/\s+/g, ' ').slice(0, 40)) : -1;
  if (idx < 0) return <pre className="context">{text}</pre>;
  const end = Math.min(text.length, idx + needle.length);
  return <pre className="context">{text.slice(0, idx)}<mark>{text.slice(idx, end)}</mark>{text.slice(end)}</pre>;
}

export default function ReviewPage() {
  const { ws } = useParams<{ ws: string }>();
  const [items, setItems] = useState<Candidate[]>([]);
  const [total, setTotal] = useState(0);
  const [status, setStatus] = useState('pending');
  const [kind, setKind] = useState('');
  const [minConf, setMinConf] = useState(0);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [detail, setDetail] = useState<Candidate | null>(null);
  const [onto, setOnto] = useState<Ontology | null>(null);
  const [msg, setMsg] = useState('');
  const [edit, setEdit] = useState<string>('');

  const load = useCallback(async () => {
    const q = new URLSearchParams({ status, min_confidence: String(minConf), limit: '200' });
    if (kind) q.set('kind', kind);
    const r = await api<{ total: number; items: Candidate[] }>(`/workspaces/${ws}/candidates?${q}`);
    setItems(r.items); setTotal(r.total);
  }, [ws, status, kind, minConf]);

  useEffect(() => { load().catch((e) => setMsg(String(e))); }, [load]);
  useEffect(() => { api(`/workspaces/${ws}/ontology`).then((r) => setOnto(r.ontology)).catch(() => {}); }, [ws]);

  async function open(c: Candidate) {
    const d = await api<Candidate>(`/workspaces/${ws}/candidates/${c.id}`);
    setDetail(d);
    setEdit(JSON.stringify(c.kind === 'entity'
      ? { class_name: d.payload.class_name, name: d.payload.name, properties: d.payload.properties, aliases: d.payload.aliases }
      : { relation: d.payload.relation, swap: false }, null, 2));
  }

  async function act(id: string, action: 'approve' | 'reject', cascade = true) {
    try {
      await post(`/workspaces/${ws}/candidates/${id}/${action}`, { cascade, note: '' });
      setMsg(`${action}d`);
      setDetail(null);
      await load();
    } catch (e) { setMsg(String(e)); }
  }

  async function saveEdit() {
    if (!detail) return;
    try {
      const r = await patch<Candidate>(`/workspaces/${ws}/candidates/${detail.id}`, JSON.parse(edit));
      setDetail({ ...detail, ...r });
      setMsg(r.errors.length ? `Saved with errors: ${r.errors.join('; ')}` : 'Saved');
      await load();
    } catch (e) { setMsg(String(e)); }
  }

  async function bulk(action: 'approve' | 'reject') {
    if (!selected.size) return;
    const r = await post(`/workspaces/${ws}/candidates/bulk`, { ids: [...selected], action, cascade: true });
    const failed = Object.keys(r.failed).length;
    setMsg(`${r.ok.length} ${action}d${failed ? `, ${failed} failed: ${Object.values(r.failed)[0]}` : ''}`);
    setSelected(new Set());
    await load();
  }

  const clean = useMemo(() => items.filter((c) => !c.errors.length && c.evidence_verified), [items]);
  const toggle = (id: string) => setSelected((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });

  return (
    <div className="grid2 wide-left">
      <section className="card">
        <div className="toolbar">
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {['pending', 'approved', 'rejected'].map((s) => <option key={s}>{s}</option>)}
          </select>
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">all kinds</option><option value="entity">entities</option><option value="relation">relations</option>
          </select>
          <label>min conf <input type="number" step="0.1" min={0} max={1} value={minConf} onChange={(e) => setMinConf(+e.target.value)} /></label>
          <span className="muted">{total} total</span>
          <div className="spacer" />
          {status === 'pending' && <>
            <button className="ghost" onClick={() => setSelected(new Set(clean.map((c) => c.id)))}>Select clean ({clean.length})</button>
            <button onClick={() => bulk('approve')} disabled={!selected.size}>Approve {selected.size || ''}</button>
            <button className="danger" onClick={() => bulk('reject')} disabled={!selected.size}>Reject</button>
          </>}
        </div>
        {msg && <p className="muted">{msg}</p>}
        <table className="cands">
          <thead><tr><th></th><th>Fact</th><th>Conf.</th><th>Evidence</th><th>Issues</th></tr></thead>
          <tbody>
            {items.map((c) => (
              <tr key={c.id} className={detail?.id === c.id ? 'sel' : ''} onClick={() => open(c)}>
                <td onClick={(e) => e.stopPropagation()}>
                  {c.status === 'pending' && <input type="checkbox" checked={selected.has(c.id)} onChange={() => toggle(c.id)} />}
                </td>
                <td>{label(c)} {c.resolved_existing && <span className="tag">matches existing</span>}</td>
                <td>{c.confidence.toFixed(2)}</td>
                <td>{c.evidence_verified ? <span className="ok">✓ verified</span> : <span className="warn">✗ not in source</span>}</td>
                <td className="err-small">{c.errors.join('; ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="card">
        {!detail ? <p className="muted">Select a candidate to see its source evidence.</p> : (
          <>
            <h3>{label(detail)}</h3>
            <p className="muted">{detail.kind} · confidence {detail.confidence.toFixed(2)} · {detail.status}
              {detail.context?.page ? ` · page ${detail.context.page}` : ''}</p>
            {detail.errors.length > 0 && <div className="error">{detail.errors.join('; ')}</div>}
            <h4>Evidence</h4>
            <blockquote>{detail.evidence}</blockquote>
            {detail.payload.extra_evidence?.length > 0 && <p className="muted">+{detail.payload.extra_evidence.length} more mentions</p>}
            {detail.context && <Highlight text={detail.context.text} needle={detail.evidence} />}
            {detail.status === 'pending' && (
              <>
                <h4>Edit</h4>
                <textarea rows={8} className="mono" value={edit} onChange={(e) => setEdit(e.target.value)} />
                {onto && detail.kind === 'relation' && (
                  <p className="hint">Relations: {onto.relations.map((r) => r.name).join(', ')}</p>
                )}
                <div className="row">
                  <button className="ghost" onClick={saveEdit}>Save edit</button>
                  <button onClick={() => act(detail.id, 'approve')}>Approve</button>
                  <button className="danger" onClick={() => act(detail.id, 'reject')}>Reject</button>
                </div>
              </>
            )}
          </>
        )}
      </section>
    </div>
  );
}
