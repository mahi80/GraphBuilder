'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, Candidate, notifyChanged, Ontology, patch, post } from '@/lib/api';

function label(c: Candidate) {
  if (c.kind === 'entity') return <><b>{c.payload.name}</b> <span className="cls">{c.payload.class_name}</span></>;
  const p = c.payload;
  return <>{p.source.name} <span className="rel">—{p.relation}→</span> {p.target.name}</>;
}

function plain(c: Candidate) {
  return c.kind === 'entity' ? c.payload.name : `${c.payload.source.name} ${c.payload.relation} ${c.payload.target.name}`;
}

function Highlight({ text, needle }: { text: string; needle: string }) {
  const idx = needle ? text.toLowerCase().indexOf(needle.toLowerCase().replace(/\s+/g, ' ').slice(0, 40)) : -1;
  if (idx < 0) return <pre className="context">{text}</pre>;
  const end = Math.min(text.length, idx + needle.length);
  return <pre className="context">{text.slice(0, idx)}<mark>{text.slice(idx, end)}</mark>{text.slice(end)}</pre>;
}

function ConfBar({ v }: { v: number }) {
  const color = v >= 0.9 ? 'var(--ok)' : v >= 0.7 ? 'var(--warn)' : 'var(--danger)';
  return <span className="confbar" title={v.toFixed(2)}><span className="track"><i style={{ width: `${Math.round(v * 100)}%`, background: color }} /></span>{v.toFixed(2)}</span>;
}

export default function ReviewPage() {
  const { ws } = useParams<{ ws: string }>();
  const [items, setItems] = useState<Candidate[]>([]);
  const [total, setTotal] = useState(0);
  const [status, setStatus] = useState('pending');
  const [kind, setKind] = useState('');
  const [minConf, setMinConf] = useState(0);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [cursor, setCursor] = useState(0);
  const [detail, setDetail] = useState<Candidate | null>(null);
  const [onto, setOnto] = useState<Ontology | null>(null);
  const [edit, setEdit] = useState<string>('');
  const [busy, setBusy] = useState(false);
  const editRef = useRef<HTMLTextAreaElement>(null);

  const load = useCallback(async () => {
    const q = new URLSearchParams({ status, min_confidence: String(minConf), limit: '200' });
    if (kind) q.set('kind', kind);
    const r = await api<{ total: number; items: Candidate[] }>(`/workspaces/${ws}/candidates?${q}`);
    setItems(r.items); setTotal(r.total);
  }, [ws, status, kind, minConf]);

  useEffect(() => { load().catch((e) => toast(String(e), 'err')); }, [load]);
  useEffect(() => { api(`/workspaces/${ws}/ontology`).then((r) => setOnto(r.ontology)).catch(() => {}); }, [ws]);

  const open = useCallback(async (c: Candidate | undefined) => {
    if (!c) { setDetail(null); return; }
    const d = await api<Candidate>(`/workspaces/${ws}/candidates/${c.id}`);
    setDetail(d);
    setEdit(JSON.stringify(c.kind === 'entity'
      ? { class_name: d.payload.class_name, name: d.payload.name, properties: d.payload.properties, aliases: d.payload.aliases }
      : { relation: d.payload.relation, swap: false }, null, 2));
  }, [ws]);

  // keep the detail pane in sync with the keyboard cursor
  useEffect(() => { open(items[Math.min(cursor, items.length - 1)]); }, [cursor, items, open]);

  const act = useCallback(async (c: Candidate, action: 'approve' | 'reject') => {
    if (c.status !== 'pending' || busy) return;
    setBusy(true);
    try {
      await post(`/workspaces/${ws}/candidates/${c.id}/${action}`, { cascade: true, note: '' });
      toast(`${action === 'approve' ? 'Approved' : 'Rejected'}: ${plain(c)}`, action === 'approve' ? 'ok' : 'info');
      setItems((xs) => xs.filter((x) => x.id !== c.id));      // optimistic: next item slides into place
      setTotal((t) => t - 1);
      notifyChanged();
    } catch (e) { toast(String(e), 'err'); } finally { setBusy(false); }
  }, [ws, busy]);

  async function saveEdit() {
    if (!detail) return;
    try {
      const r = await patch<Candidate>(`/workspaces/${ws}/candidates/${detail.id}`, JSON.parse(edit));
      setDetail({ ...detail, ...r });
      setItems((xs) => xs.map((x) => (x.id === r.id ? { ...x, ...r } : x)));
      toast(r.errors.length ? `Saved with errors: ${r.errors.join('; ')}` : 'Edit saved', r.errors.length ? 'err' : 'ok');
    } catch (e) { toast(String(e), 'err'); }
  }

  async function bulk(action: 'approve' | 'reject') {
    if (!selected.size) return;
    const r = await post(`/workspaces/${ws}/candidates/bulk`, { ids: [...selected], action, cascade: true });
    const failed = Object.keys(r.failed).length;
    toast(`${r.ok.length} ${action}d${failed ? `, ${failed} failed` : ''}`, failed ? 'err' : 'ok');
    setSelected(new Set());
    await load(); notifyChanged();
  }

  // keyboard: j/k or ↓/↑ move · a approve · r reject · x select · e edit
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      const cur = items[cursor];
      if (e.key === 'j' || e.key === 'ArrowDown') { setCursor((c) => Math.min(c + 1, items.length - 1)); e.preventDefault(); }
      else if (e.key === 'k' || e.key === 'ArrowUp') { setCursor((c) => Math.max(c - 1, 0)); e.preventDefault(); }
      else if (e.key === 'a' && cur) act(cur, 'approve');
      else if (e.key === 'r' && cur) act(cur, 'reject');
      else if (e.key === 'x' && cur) setSelected((s) => { const n = new Set(s); n.has(cur.id) ? n.delete(cur.id) : n.add(cur.id); return n; });
      else if (e.key === 'e') { editRef.current?.focus(); e.preventDefault(); }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [items, cursor, act]);

  const clean = useMemo(() => items.filter((c) => !c.errors.length && c.evidence_verified), [items]);
  const toggle = (id: string) => setSelected((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });

  return (
    <div className="grid2 wide-left">
      <section className="card">
        <div className="toolbar">
          <select value={status} onChange={(e) => { setStatus(e.target.value); setCursor(0); }}>
            {['pending', 'approved', 'rejected'].map((s) => <option key={s}>{s}</option>)}
          </select>
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">all kinds</option><option value="entity">entities</option><option value="relation">relations</option>
          </select>
          <label>min conf <input type="number" step="0.1" min={0} max={1} value={minConf} onChange={(e) => setMinConf(+e.target.value)} style={{ width: 64 }} /></label>
          <span className="muted">{total} total</span>
          <div className="spacer" />
          {status === 'pending' && <>
            <button className="ghost" onClick={() => setSelected(new Set(clean.map((c) => c.id)))}>Select clean ({clean.length})</button>
            <button onClick={() => bulk('approve')} disabled={!selected.size}>Approve {selected.size || ''}</button>
            <button className="danger" onClick={() => bulk('reject')} disabled={!selected.size}>Reject</button>
          </>}
        </div>
        {items.length === 0 ? (
          <div className="empty">{status === 'pending' ? '🎉 Nothing to review. Add documents on the Ingest tab.' : 'No items.'}</div>
        ) : (
          <table className="cands">
            <thead><tr><th></th><th>Fact</th><th>Confidence</th><th>Evidence</th><th></th></tr></thead>
            <tbody>
              {items.map((c, i) => (
                <tr key={c.id} className={i === cursor ? 'sel' : ''} onClick={() => setCursor(i)}>
                  <td onClick={(e) => e.stopPropagation()}>
                    {c.status === 'pending' && <input type="checkbox" checked={selected.has(c.id)} onChange={() => toggle(c.id)} />}
                  </td>
                  <td>{label(c)} {c.resolved_existing && <span className="tag">matches existing</span>}
                    {c.errors.length > 0 && <div className="err-small">{c.errors[0]}</div>}</td>
                  <td><ConfBar v={c.confidence} /></td>
                  <td>{c.evidence_verified ? <span className="ok">✓ verified</span> : <span className="warn">✗ not in source</span>}</td>
                  <td className="row-actions" onClick={(e) => e.stopPropagation()}>
                    {c.status === 'pending' && <>
                      <button className="icon ok-btn" title="Approve (a)" onClick={() => act(c, 'approve')} disabled={c.errors.length > 0}>✓</button>
                      <button className="icon no-btn" title="Reject (r)" onClick={() => act(c, 'reject')}>✗</button>
                    </>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="hint kbd">Keyboard: <kbd>j</kbd>/<kbd>k</kbd> move · <kbd>a</kbd> approve · <kbd>r</kbd> reject · <kbd>x</kbd> select · <kbd>e</kbd> edit</p>
      </section>
      <section className="card sticky">
        {!detail ? <p className="muted">Select a candidate to see its source evidence.</p> : (
          <>
            <h3>{label(detail)}</h3>
            <p className="muted">{detail.kind} · <ConfBar v={detail.confidence} /> · {detail.status}
              {detail.context?.page ? ` · page ${detail.context.page}` : ''}</p>
            {detail.errors.length > 0 && <div className="error">{detail.errors.join('; ')}</div>}
            <h4>Evidence</h4>
            <blockquote>{detail.evidence}</blockquote>
            {detail.payload.extra_evidence?.length > 0 && <p className="muted">+{detail.payload.extra_evidence.length} more mentions</p>}
            {detail.context && <Highlight text={detail.context.text} needle={detail.evidence} />}
            {detail.status === 'pending' && (
              <>
                <h4>Edit</h4>
                <textarea ref={editRef} rows={7} className="mono" value={edit} onChange={(e) => setEdit(e.target.value)} />
                {onto && detail.kind === 'relation' && <p className="hint">Relations: {onto.relations.map((r) => r.name).join(', ')}</p>}
                <div className="row">
                  <button className="ghost" onClick={saveEdit}>Save edit</button>
                  <button onClick={() => act(detail, 'approve')} disabled={detail.errors.length > 0}>Approve</button>
                  <button className="danger" onClick={() => act(detail, 'reject')}>Reject</button>
                </div>
              </>
            )}
          </>
        )}
      </section>
    </div>
  );
}
