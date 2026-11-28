'use client';

// History: what was true when, and who decided. Contract: docs/features/temporal.md.

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, getMe, Job, notifyChanged, post } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';
import { ErrorBox, Loading, Modal, Section, useConfirm } from '@/app/admin/ui';

type Version = {
  id: string; element_id: string; kind: 'entity' | 'relation'; class_name: string; name: string; payload: Record<string, any>;
  valid_from: string | null; valid_to: string | null; recorded_at: string; retired_at: string | null;
  supersedes_id: string | null; superseded_by_id: string | null; reason: 'asserted' | 'corrected' | 'retracted' | 'derived';
  manual: boolean; actor: string; note: string; product: string; version: string; current: boolean;
  previous?: { id: string; payload: Record<string, any>; valid_from: string | null; valid_to: string | null }; changed?: string[];
};
type AsOf = { valid_at: string; known_at: string; total: number; facts: Version[] };
type Changes = { since: string; until: string; by: string; limit: number; counts: { added: number; corrected: number; retracted: number };
  added: Version[]; corrected: Version[]; retracted: Version[]; truncated: boolean };
type Entry = { seq: number; at: string; actor: string; action: string; subject_type: string; subject_id: string;
  before: unknown; after: unknown; note: string; hash: string };
type Ledger = { total: number; next_before_seq: number | null; entries: Entry[] };
type Verify = { ok: boolean; checked: number; head_seq: number; head_hash: string; first_broken: { seq: number; problem: string } | null };

const LEVEL: Record<string, number> = { viewer: 0, reviewer: 1, editor: 2, admin: 3 };
const ACTIONS = ['approve', 'reject', 'correct', 'retract', 'merge', 'unmerge', 'derive', 'ontology_change', 'config_change'];
const ACTION_WORDS: Record<string, string> = { approve: 'approved', reject: 'rejected', correct: 'corrected', retract: 'retracted',
  merge: 'merged', unmerge: 'un-merged', derive: 'derived', ontology_change: 'ontology changed', config_change: 'settings changed' };
const REASON_PILL: Record<string, string> = { asserted: 'done', derived: 'running', corrected: 'warn', retracted: 'failed' };
const REASON_WORDS: Record<string, string> = { asserted: 'approved', derived: 'derived by a rule', corrected: 'corrected', retracted: 'retracted' };
const TABS = [['asof', 'As of a date'], ['changes', 'What changed'], ['ledger', 'Decision ledger']] as const;
type TabId = typeof TABS[number][0];
const PAGE = 100;

const when = (iso: string | null | undefined) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
};
const pad = (n: number) => String(n).padStart(2, '0');
/** Date → value of an <input type="datetime-local"> in the browser's time zone */
const toLocalInput = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
const isoToLocalInput = (iso: string | null) => { if (!iso) return ''; const d = new Date(iso); return Number.isNaN(d.getTime()) ? '' : toLocalInput(d); };
/** value of a datetime-local input → ISO 8601 UTC, or '' when empty / invalid */
const localToIso = (v: string) => { if (!v) return ''; const d = new Date(v); return Number.isNaN(d.getTime()) ? '' : d.toISOString(); };
const period = (v: { valid_from: string | null; valid_to: string | null }) =>
  `${v.valid_from ? when(v.valid_from) : 'the beginning'} → ${v.valid_to ? when(v.valid_to) : 'still true'}`;
const show = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v);
const qs = (params: Record<string, string | number | null | undefined>) => {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== '' && v != null) u.set(k, String(v));
  const s = u.toString();
  return s ? `?${s}` : '';
};

/** A date-time picker that means "now" until the user picks something. */
function TimePick({ label, help, value, onChange, disabled }: { label: string; help: string; value: string; onChange: (v: string) => void;
  disabled?: boolean }) {
  const [now, setNow] = useState('');
  useEffect(() => { setNow(toLocalInput(new Date())); }, []);       // after mount: the server render has no time zone
  const id = `tp-${label.toLowerCase().replace(/\W+/g, '-')}`;
  return (
    <div className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div className="row" style={{ margin: 0, minHeight: 26 }}><label htmlFor={id}><b>{label}</b></label>
        {value ? <button type="button" className="ghost small-btn" disabled={disabled} aria-label={`${label}: back to now`}
          onClick={() => onChange('')}>Back to now</button> : <span className="pill">now</span>}</div>
      <input id={id} type="datetime-local" value={value || now} disabled={disabled} onChange={(e) => onChange(e.target.value)} />
      <span className="hint">{help}</span>
    </div>
  );
}

function FactTable({ facts, onOpen, extra }: { facts: Version[]; onOpen: (id: string) => void; extra?: 'changed' }) {
  return (
    <div style={{ overflowX: 'auto' }}>
      <table className="cands">
        <thead><tr><th>Fact</th><th>Type</th><th>True from → until</th><th>Recorded</th><th>How</th>{extra && <th>What changed</th>}</tr></thead>
        <tbody>
          {facts.map((f) => (
            <tr key={f.id} tabIndex={0} role="button" aria-label={`Show the history of ${f.name}`} onClick={() => onOpen(f.element_id)}
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onOpen(f.element_id); } }}>
              <td><b>{f.name || f.element_id}</b>{f.product && <span className="tag">{f.product}{f.version ? ` ${f.version}` : ''}</span>}</td>
              <td><span className={f.kind === 'relation' ? 'rel' : 'cls'}>{f.class_name}</span>
                <span className="muted small"> {f.kind === 'relation' ? 'link' : 'thing'}</span></td>
              <td className="small">{period(f)}</td>
              <td className="small">{when(f.recorded_at)}<div className="muted">{f.actor}</div></td>
              <td><span className={`pill ${REASON_PILL[f.reason] ?? ''}`}>{REASON_WORDS[f.reason] ?? f.reason}</span></td>
              {extra && <td className="small">{f.changed?.length ? f.changed.join(', ') : '—'}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── one fact: version history + reviewer actions ─────────────────────────────
type PropRow = { key: string; value: string; orig: unknown; isNew: boolean; removed: boolean };

function CorrectForm({ ws, v, onDone, onCancel }: { ws: string; v: Version; onDone: () => void; onCancel: () => void }) {
  const isEntity = v.kind === 'entity';
  const [name, setName] = useState(String(v.payload?.name ?? v.name ?? ''));
  const [aliases, setAliases] = useState((Array.isArray(v.payload?.aliases) ? v.payload.aliases : []).join(', '));
  const [props, setProps] = useState<PropRow[]>(() => Object.entries((v.payload?.properties ?? {}) as Record<string, unknown>)
    .map(([key, val]) => ({ key, value: show(val), orig: val, isNew: false, removed: false })));
  const [from, setFrom] = useState(isoToLocalInput(v.valid_from));
  const [to, setTo] = useState(isoToLocalInput(v.valid_to));
  const [open, setOpen] = useState(!v.valid_to);
  const [note, setNote] = useState('');
  const [problem, setProblem] = useState('');
  const [busy, setBusy] = useState(false);
  const setProp = (i: number, patch: Partial<PropRow>) => setProps((xs) => xs.map((x, j) => (j === i ? { ...x, ...patch } : x)));

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    const payload: Record<string, unknown> = {};
    if (isEntity) {
      if (!name.trim()) { setProblem('The name cannot be empty.'); return; }
      if (name.trim() !== String(v.payload?.name ?? v.name ?? '')) payload.name = name.trim();
      const list = aliases.split(',').map((x) => x.trim()).filter(Boolean);
      const old: string[] = Array.isArray(v.payload?.aliases) ? v.payload.aliases : [];
      if (JSON.stringify(list) !== JSON.stringify(old)) payload.aliases = list;
    }
    const changed: Record<string, unknown> = {};
    const seen = new Set<string>();
    for (const p of props) {
      const key = p.key.trim();
      if (p.isNew && !key && !p.value.trim()) continue;
      if (!key) { setProblem('Every property needs a name.'); return; }
      if (seen.has(key)) { setProblem(`The property "${key}" appears twice.`); return; }
      seen.add(key);
      if (p.removed) { if (!p.isNew) changed[key] = null; continue; }
      if (!p.isNew && p.value === show(p.orig)) continue;
      // keep numbers and yes/no values as such when the original was one
      let val: unknown = p.value;
      if (typeof p.orig === 'number' && p.value.trim() !== '' && Number.isFinite(Number(p.value))) val = Number(p.value);
      else if (typeof p.orig === 'boolean' && /^(true|false)$/i.test(p.value.trim())) val = p.value.trim().toLowerCase() === 'true';
      changed[key] = val;
    }
    if (Object.keys(changed).length) payload.properties = changed;
    const body: Record<string, unknown> = { element_id: v.element_id, payload, reason_note: note.trim() };
    const fromIso = localToIso(from);
    if (!fromIso) { setProblem('"True from" needs a date and time.'); return; }
    if (from !== isoToLocalInput(v.valid_from)) body.valid_from = fromIso;
    if (open) { if (v.valid_to) body.valid_to = null; }
    else {
      const toIso = localToIso(to);
      if (!toIso) { setProblem('Pick the date the fact stopped being true, or tick "still true".'); return; }
      if (toIso <= fromIso) { setProblem('"True until" must be later than "true from".'); return; }
      if (to !== isoToLocalInput(v.valid_to)) body.valid_to = toIso;
    }
    if (!Object.keys(payload).length && !('valid_from' in body) && !('valid_to' in body)) { setProblem('Nothing was changed yet.'); return; }
    if (!note.trim()) { setProblem('Add a short note saying why, so others can follow the decision later.'); return; }
    setProblem(''); setBusy(true);
    try {
      await post(`/workspaces/${ws}/temporal/correct`, body);
      toast('Correction saved. The earlier version is kept in the history.');
      notifyChanged(); onDone();
    } catch (err) { setProblem(errMsg(err)); toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  return (
    <form onSubmit={save} noValidate>
      <p className="hint" style={{ marginTop: 0 }}>A correction adds a new version; the old one stays visible in the history with your name
        and note.{!isEntity && ' For a link you can change its properties and the period it was true. To change what it connects, retract it and approve the right one.'}</p>
      <div className="form-grid">
        {isEntity && (
          <>
            <label htmlFor="cx-name"><span>Name</span>
              <input id="cx-name" style={{ width: '100%', marginLeft: 0 }} value={name} disabled={busy} onChange={(e) => setName(e.target.value)} /></label>
            <label htmlFor="cx-aliases"><span>Also known as</span>
              <input id="cx-aliases" style={{ width: '100%', marginLeft: 0 }} value={aliases} disabled={busy} placeholder="separate with commas"
                onChange={(e) => setAliases(e.target.value)} /></label>
          </>
        )}
        <label htmlFor="cx-from"><span>True from</span>
          <input id="cx-from" type="datetime-local" style={{ width: '100%', marginLeft: 0 }} value={from} disabled={busy}
            onChange={(e) => setFrom(e.target.value)} /></label>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 13 }}>
          <label htmlFor="cx-to" style={{ display: 'block' }}>True until</label>
          <input id="cx-to" type="datetime-local" style={{ width: '100%', marginLeft: 0 }} value={open ? '' : to} disabled={busy || open}
            onChange={(e) => setTo(e.target.value)} />
          <label className="check small" style={{ margin: 0 }}><input type="checkbox" checked={open} disabled={busy}
            onChange={(e) => setOpen(e.target.checked)} />Still true (no end date)</label>
        </div>
        <div className="span2">
          <div className="small" style={{ marginBottom: 4 }}>Properties</div>
          {props.length === 0 && <div className="muted small">No properties yet.</div>}
          {props.map((p, i) => (
            <div className="row" key={i} style={{ opacity: p.removed ? 0.5 : 1 }}>
              <input aria-label={`Property ${i + 1} name`} style={{ flex: 1 }} value={p.key} disabled={busy || !p.isNew} placeholder="name"
                onChange={(e) => setProp(i, { key: e.target.value })} />
              <input aria-label={`Value of ${p.key || `property ${i + 1}`}`} style={{ flex: 2, textDecoration: p.removed ? 'line-through' : undefined }}
                value={p.value} disabled={busy || p.removed} placeholder="value" onChange={(e) => setProp(i, { value: e.target.value })} />
              <button type="button" className="ghost small-btn" disabled={busy} aria-label={`${p.removed ? 'Keep' : 'Remove'} ${p.key || `property ${i + 1}`}`}
                onClick={() => (p.isNew ? setProps((xs) => xs.filter((_, j) => j !== i)) : setProp(i, { removed: !p.removed }))}>
                {p.removed ? 'Keep' : 'Remove'}</button>
            </div>
          ))}
          <button type="button" className="ghost small-btn" disabled={busy}
            onClick={() => setProps((xs) => [...xs, { key: '', value: '', orig: undefined, isNew: true, removed: false }])}>+ Add property</button>
        </div>
        <label htmlFor="cx-note" className="span2"><span>Why? <span className="hint">(kept in the decision ledger)</span></span>
          <input id="cx-note" style={{ width: '100%', marginLeft: 0 }} value={note} disabled={busy} maxLength={500}
            placeholder="e.g. per the 2024 annual report" onChange={(e) => setNote(e.target.value)} /></label>
      </div>
      {problem && <div className="error" role="alert">{problem}</div>}
      <div className="row"><div className="spacer" />
        <button type="button" className="ghost" disabled={busy} onClick={onCancel}>Cancel</button>
        <button type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save correction'}</button></div>
    </form>
  );
}

function FactPanel({ ws, elementId, canReview, onClose, onChanged }: { ws: string; elementId: string; canReview: boolean;
  onClose: () => void; onChanged: () => void }) {
  const [versions, setVersions] = useState<Version[] | null>(null);
  const [err, setErr] = useState('');
  const [mode, setMode] = useState<'view' | 'correct' | 'retract'>('view');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await api<{ versions: Version[] }>(`/workspaces/${ws}/temporal/history/${encodeURIComponent(elementId)}`);
      setVersions(r.versions); setErr('');
    } catch (e) { setErr(errMsg(e)); toast(errMsg(e), 'err'); }
  }, [ws, elementId]);
  useEffect(() => { load(); }, [load]);

  const last = versions?.length ? versions[versions.length - 1] : null;
  const current = last && last.current && last.reason !== 'retracted' ? last : null;
  const title = last ? `History of ${last.name || elementId}` : 'Fact history';

  async function retract() {
    if (busy) return;
    setBusy(true);
    try {
      const r = await post<{ retracted: string[] }>(`/workspaces/${ws}/temporal/retract`, { element_id: elementId, reason_note: note.trim() });
      const also = r.retracted.length - 1;
      toast(`Retracted${also > 0 ? ` together with ${also} attached link${also === 1 ? '' : 's'}` : ''}. The history is kept.`);
      setMode('view'); setNote(''); notifyChanged(); onChanged(); await load();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }

  return (
    <Modal title={title} onClose={() => { if (!busy) onClose(); }}>
      {err && !versions ? <ErrorBox text={err} onRetry={load} /> : !versions ? <Loading what="Loading history" /> : mode === 'correct' && current ? (
        <CorrectForm ws={ws} v={current} onCancel={() => setMode('view')} onDone={() => { setMode('view'); onChanged(); load(); }} />
      ) : mode === 'retract' && current ? (
        <div role="alertdialog" aria-label="Confirm retraction">
          <p>Retract <b>{current.name}</b>?</p>
          <p>This <b>removes the fact from the graph</b>, so it no longer appears in answers or exploration
            {current.kind === 'entity' ? ', together with the links attached to it' : ''}. <b>Its history is kept</b>: every version,
            who decided and why stay visible here and in the decision ledger. To bring it back, approve it again in Review.</p>
          <label htmlFor="rx-note" className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}><span>Why? (kept in the decision ledger)</span>
            <input id="rx-note" style={{ marginLeft: 0, width: '100%' }} value={note} disabled={busy} maxLength={500}
              placeholder="e.g. wrong company, source was outdated" onChange={(e) => setNote(e.target.value)} /></label>
          <div className="row" style={{ marginTop: 12 }}><div className="spacer" />
            <button className="ghost" disabled={busy} onClick={() => setMode('view')}>Cancel</button>
            <button className="danger" disabled={busy || !note.trim()} onClick={retract}>{busy ? 'Retracting…' : 'Retract fact'}</button></div>
        </div>
      ) : (
        <>
          <p className="hint" style={{ marginTop: 0 }}>Oldest first. Nothing is ever overwritten: a correction or retraction adds a new entry
            and marks the one it replaces.</p>
          {canReview && (current ? (
            <div className="toolbar">
              <button className="small-btn" onClick={() => setMode('correct')}>Correct</button>
              <button className="ghost small-btn" onClick={() => setMode('retract')}>Retract</button>
              <span className="hint">Correct fixes the details or the period; Retract takes the fact out of the graph.</span>
            </div>
          ) : <p className="muted small">This fact is retracted, so there is nothing to correct. Approve it again in Review to bring it back.</p>)}
          <ol style={{ listStyle: 'none', margin: 0, padding: 0 }}>
            {versions.map((v, i) => {
              const props = Object.entries((v.payload?.properties ?? {}) as Record<string, unknown>);
              const replacedBy = v.superseded_by_id ? versions.findIndex((x) => x.id === v.superseded_by_id) : -1;
              const replaces = v.supersedes_id ? versions.findIndex((x) => x.id === v.supersedes_id) : -1;
              return (
                <li key={v.id} style={{ borderLeft: `3px solid ${v.current && v.reason !== 'retracted' ? 'var(--ok)' : 'var(--line)'}`,
                  padding: '4px 0 12px 12px', marginLeft: 6 }}>
                  <div className="row wrap" style={{ margin: 0 }}>
                    <b>{i + 1}.</b>
                    <span className={`pill ${REASON_PILL[v.reason] ?? ''}`}>{REASON_WORDS[v.reason] ?? v.reason}</span>
                    {v.current && v.reason !== 'retracted' && <span className="pill done">current</span>}
                    {v.manual && <span className="tag">edited by a person</span>}
                    <span className="small">{when(v.recorded_at)} by <b>{v.actor || 'unknown'}</b></span>
                  </div>
                  {v.reason === 'retracted' ? (
                    <div className="small">Removed from the graph.{replaces >= 0 && ` Replaces entry ${replaces + 1}.`}</div>
                  ) : (
                    <>
                      <div><b>{v.name}</b> <span className={v.kind === 'relation' ? 'rel' : 'cls'}>{v.class_name}</span></div>
                      <div className="small">True: {period(v)}</div>
                      {Array.isArray(v.payload?.aliases) && v.payload.aliases.length > 0 && <div className="small muted">Also known as: {v.payload.aliases.join(', ')}</div>}
                      {props.length > 0 && <div className="props" style={{ wordBreak: 'break-word' }}>{props.map(([k, val]) => `${k}: ${show(val)}`).join(' · ')}</div>}
                      {replaces >= 0 && <div className="small muted">Replaces entry {replaces + 1}.</div>}
                    </>
                  )}
                  {v.note && <blockquote className="small">{v.note}</blockquote>}
                  {v.retired_at && v.reason !== 'retracted' && (
                    <div className="small warn">Replaced on {when(v.retired_at)}{replacedBy >= 0 ? ` by entry ${replacedBy + 1}` : ''}.</div>
                  )}
                </li>
              );
            })}
          </ol>
          <div className="row"><span className="muted small mono">{elementId}</span><div className="spacer" /><button onClick={onClose}>Close</button></div>
        </>
      )}
    </Modal>
  );
}

// ── tab (a): as of a date ────────────────────────────────────────────────────
function AsOfTab({ ws, onOpen, stamp }: { ws: string; onOpen: (id: string) => void; stamp: number }) {
  const [validAt, setValidAt] = useState('');
  const [knownAt, setKnownAt] = useState('');
  const [cls, setCls] = useState('');
  const [q, setQ] = useState('');
  const [kind, setKind] = useState('');
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<AsOf | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const [names, setNames] = useState<string[]>([]);
  const filters = useRef({ validAt, knownAt, cls, q, kind });
  filters.current = { validAt, knownAt, cls, q, kind };

  const load = useCallback(async (off: number) => {
    const f = filters.current;
    setBusy(true);
    try {
      setData(await api<AsOf>(`/workspaces/${ws}/temporal/as-of${qs({ valid_at: localToIso(f.validAt), known_at: localToIso(f.knownAt),
        class_name: f.cls.trim(), q: f.q.trim(), kind: f.kind, limit: PAGE, offset: off })}`));
      setOffset(off); setErr('');
    } catch (e) { setErr(errMsg(e)); toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }, [ws]);
  useEffect(() => { load(0); }, [load, stamp]);
  useEffect(() => {
    api<{ ontology: { classes: { name: string }[]; relations: { name: string }[] } }>(`/workspaces/${ws}/ontology`)
      .then((r) => setNames(Array.from(new Set([...r.ontology.classes, ...r.ontology.relations].map((x) => x.name))).sort()))
      .catch(() => { /* the filter still works as free text */ });
  }, [ws]);

  return (
    <Section title="As of a date" help="See the facts as they stood at a moment in time. Pick when they should have been true, and how much the system knew at that point.">
      <form onSubmit={(e) => { e.preventDefault(); load(0); }}>
        <div className="row wrap" style={{ alignItems: 'flex-start', gap: 16 }}>
          <TimePick label="True on" help="Facts that held in the real world at this moment." value={validAt} onChange={setValidAt} disabled={busy} />
          <TimePick label="As we knew it on" help="Ignore anything approved or corrected after this moment." value={knownAt} onChange={setKnownAt} disabled={busy} />
        </div>
        <div className="toolbar" style={{ marginTop: 8 }}>
          <label className="small">Type
            <input list="hist-classes" value={cls} disabled={busy} placeholder="any class or link" onChange={(e) => setCls(e.target.value)} /></label>
          <datalist id="hist-classes">{names.map((n) => <option key={n} value={n} />)}</datalist>
          <label className="small">Kind
            <select value={kind} disabled={busy} onChange={(e) => setKind(e.target.value)}>
              <option value="">things and links</option><option value="entity">things only</option><option value="relation">links only</option>
            </select></label>
          <label className="small">Name contains
            <input value={q} disabled={busy} placeholder="search text" onChange={(e) => setQ(e.target.value)} /></label>
          <button type="submit" disabled={busy}>{busy ? 'Looking…' : 'Show facts'}</button>
        </div>
      </form>
      {err && !data ? <ErrorBox text={err} onRetry={() => load(offset)} /> : !data ? <Loading what="Loading facts" /> : (
        <>
          <div className="toolbar">
            <span className="muted small">{data.total ? `${offset + 1}–${Math.min(offset + PAGE, data.total)} of ${data.total} facts` : '0 facts'}
              {' '}true on {when(data.valid_at)}, as known on {when(data.known_at)}</span>
            <div className="spacer" />
            <button className="ghost small-btn" disabled={busy || offset === 0} onClick={() => load(Math.max(0, offset - PAGE))}>← Previous</button>
            <button className="ghost small-btn" disabled={busy || offset + PAGE >= data.total} onClick={() => load(offset + PAGE)}>Next →</button>
          </div>
          {data.facts.length === 0
            ? <div className="empty">No facts match. Facts appear here once they are approved in Review; try a later date or clear the filters.</div>
            : <><FactTable facts={data.facts} onOpen={onOpen} /><p className="hint">Click a fact to see every version of it and who decided.</p></>}
        </>
      )}
    </Section>
  );
}

// ── tab (b): what changed ────────────────────────────────────────────────────
function ChangesTab({ ws, onOpen, stamp }: { ws: string; onOpen: (id: string) => void; stamp: number }) {
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');
  const [by, setBy] = useState<'recorded' | 'valid'>('recorded');
  const [data, setData] = useState<Changes | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const filters = useRef({ since, until, by });
  filters.current = { since, until, by };

  const load = useCallback(async (first = false) => {
    const f = filters.current;
    let from = f.since;
    if (first && !from) { from = toLocalInput(new Date(Date.now() - 7 * 86400000)); setSince(from); }
    const sinceIso = localToIso(from);
    if (!sinceIso) { toast('Pick the start of the period first', 'err'); return; }
    setBusy(true);
    try {
      setData(await api<Changes>(`/workspaces/${ws}/temporal/changes${qs({ since: sinceIso, until: localToIso(f.until), by: f.by })}`));
      setErr('');
    } catch (e) { setErr(errMsg(e)); toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }, [ws]);
  useEffect(() => { load(true); }, [load, stamp]);

  const lists: [keyof Changes['counts'], string, string][] = by === 'recorded'
    ? [['added', 'Added', 'new facts approved'], ['corrected', 'Corrected', 'facts changed'], ['retracted', 'Retracted', 'facts taken out']]
    : [['added', 'Started', 'facts that began to be true'], ['corrected', 'Corrected', 'of those, corrected ones'], ['retracted', 'Ended', 'facts that stopped being true']];
  return (
    <Section title="What changed" help="Compare two moments: what was added, corrected or retracted in between. Use two release dates to see what changed between releases.">
      <form className="row wrap" style={{ alignItems: 'flex-start', gap: 16 }} onSubmit={(e) => { e.preventDefault(); load(); }}>
        <label className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}><span className="row" style={{ margin: 0, minHeight: 26 }}><b>From</b></span>
          <input type="datetime-local" style={{ marginLeft: 0 }} value={since} disabled={busy} required onChange={(e) => setSince(e.target.value)} />
          <span className="hint">Start of the period.</span></label>
        <TimePick label="Until" help="End of the period (not included)." value={until} onChange={setUntil} disabled={busy} />
        <label className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}><b>Look at</b>
          <select style={{ marginLeft: 0 }} value={by} disabled={busy} onChange={(e) => setBy(e.target.value as 'recorded' | 'valid')}>
            <option value="recorded">when we learned it</option><option value="valid">when it changed in the real world</option>
          </select>
          <span className="hint">{by === 'recorded' ? 'Decisions made in the period.' : 'Facts that started or stopped being true in the period.'}</span></label>
        <button type="submit" disabled={busy} style={{ alignSelf: 'center' }}>{busy ? 'Comparing…' : 'Show changes'}</button>
      </form>
      {err && !data ? <ErrorBox text={err} onRetry={() => load()} /> : !data ? <Loading what="Loading changes" /> : (
        <>
          <div className="est-grid" style={{ gridTemplateColumns: 'repeat(3, 1fr)', margin: '12px 0' }}>
            {lists.map(([key, label, sub]) => (
              <div key={key}><div className={`big ${key === 'added' ? 'ok' : ''}`}>{data.counts[key]}</div><div><b>{label}</b></div>
                <div className="muted small">{sub}</div></div>
            ))}
          </div>
          <p className="muted small">{when(data.since)} → {when(data.until)}
            {data.truncated && <span className="warn"> · only the first {data.limit} of each list are shown; narrow the period to see the rest</span>}</p>
          {data.counts.added + data.counts.corrected + data.counts.retracted === 0
            ? <div className="empty">Nothing changed in this period.</div>
            : lists.map(([key, label]) => data[key].length > 0 && (
              <div key={key}><h4>{label} ({data.counts[key]})</h4>
                <FactTable facts={data[key]} onOpen={onOpen} extra={key === 'added' ? undefined : 'changed'} /></div>
            ))}
        </>
      )}
    </Section>
  );
}

// ── tab (c): decision ledger ─────────────────────────────────────────────────
function LedgerTab({ ws, onOpen, isAdmin, stamp }: { ws: string; onOpen: (id: string) => void; isAdmin: boolean; stamp: number }) {
  const [action, setAction] = useState('');
  const [actor, setActor] = useState('');
  const [subject, setSubject] = useState('');
  const [since, setSince] = useState('');
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [total, setTotal] = useState(0);
  const [next, setNext] = useState<number | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState('');
  const [openSeq, setOpenSeq] = useState<number | null>(null);
  const [verify, setVerify] = useState<Verify | null>(null);
  const filters = useRef({ action, actor, subject, since });
  filters.current = { action, actor, subject, since };

  const load = useCallback(async (before: number | null) => {
    const f = filters.current;
    setBusy(before ? 'more' : 'load');
    try {
      const r = await api<Ledger>(`/workspaces/${ws}/ledger${qs({ action: f.action, actor: f.actor.trim(), subject_id: f.subject.trim(),
        since: localToIso(f.since), before_seq: before, limit: PAGE })}`);
      setEntries((xs) => (before && xs ? [...xs, ...r.entries] : r.entries));
      setTotal(r.total); setNext(r.next_before_seq); setErr('');
    } catch (e) { setErr(errMsg(e)); toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }, [ws]);
  useEffect(() => { load(null); }, [load, stamp]);

  async function runVerify() {
    setBusy('verify');
    try {
      const r = await api<Verify>(`/workspaces/${ws}/ledger/verify`);
      setVerify(r);
      toast(r.ok ? `Ledger is intact (${r.checked} entries checked)` : `Ledger problem at entry ${r.first_broken?.seq}`, r.ok ? 'ok' : 'err');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  return (
    <Section title="Decision ledger" help="Every approval, rejection, correction and retraction, newest first. Entries cannot be edited or deleted."
      right={isAdmin && <button className="ghost small-btn" disabled={!!busy} onClick={runVerify}>{busy === 'verify' ? 'Checking…' : 'Verify ledger'}</button>}>
      {verify && (verify.ok ? (
        <div className="banner" style={{ background: '#dcfce7', color: 'var(--ok)', margin: '0 0 10px' }} role="status">
          <span><b>The ledger is intact.</b> {verify.checked} entries checked; nothing was changed, removed or inserted.
            {verify.head_hash && <> Latest entry #{verify.head_seq}, fingerprint <code>{verify.head_hash.slice(0, 16)}…</code> (keep a copy
              outside the system to also detect removal of the newest entries).</>}</span>
        </div>
      ) : (
        <div className="error" role="alert"><b>The ledger does not add up.</b> First broken entry: #{verify.first_broken?.seq ?? '?'}{' '}
          ({verify.first_broken?.problem ?? 'unknown problem'}). The {verify.checked} entries before it are intact. Tell your administrator
          or security team.</div>
      ))}
      <form className="toolbar" onSubmit={(e) => { e.preventDefault(); load(null); }}>
        <label className="small">Decision
          <select value={action} disabled={!!busy} onChange={(e) => setAction(e.target.value)}>
            <option value="">any</option>{ACTIONS.map((a) => <option key={a} value={a}>{ACTION_WORDS[a] ?? a}</option>)}</select></label>
        <label className="small">By
          <input value={actor} disabled={!!busy} placeholder="exact user name" onChange={(e) => setActor(e.target.value)} /></label>
        <label className="small">About
          <input value={subject} disabled={!!busy} placeholder="fact id" onChange={(e) => setSubject(e.target.value)} /></label>
        <label className="small">Since
          <input type="datetime-local" value={since} disabled={!!busy} onChange={(e) => setSince(e.target.value)} /></label>
        <button type="submit" disabled={!!busy}>{busy === 'load' ? 'Loading…' : 'Filter'}</button>
      </form>
      {err && !entries ? <ErrorBox text={err} onRetry={() => load(null)} /> : !entries ? <Loading what="Loading the ledger" />
        : entries.length === 0 ? <div className="empty">No decisions recorded{action || actor || subject || since ? ' for these filters' : ' yet. They appear as facts are reviewed'}.</div> : (
          <>
            <div style={{ overflowX: 'auto' }}>
              <table>
                <thead><tr><th>#</th><th>When</th><th>Decision</th><th>By</th><th>About</th><th>Note</th><th><span className="small">Details</span></th></tr></thead>
                <tbody>
                  {entries.map((e) => {
                    const isFact = e.subject_type === 'entity' || e.subject_type === 'relation';
                    const label = (e.after as any)?.payload?.name ?? (e.before as any)?.payload?.name ?? (e.after as any)?.name ?? (e.before as any)?.name;
                    return [
                      <tr key={e.seq}>
                        <td className="muted small">{e.seq}</td>
                        <td className="small" style={{ whiteSpace: 'nowrap' }}>{when(e.at)}</td>
                        <td><span className="pill">{ACTION_WORDS[e.action] ?? e.action}</span></td>
                        <td>{e.actor}</td>
                        <td style={{ wordBreak: 'break-word' }}><span className="muted small">{e.subject_type} </span>
                          {isFact ? <button className="ghost small-btn" style={{ whiteSpace: 'normal', textAlign: 'left' }}
                            aria-label={`Show the history of ${typeof label === 'string' ? label : e.subject_id}`}
                            onClick={() => onOpen(e.subject_id)}>{typeof label === 'string' && label ? label : <span className="mono">{e.subject_id}</span>}</button>
                            : <span className="mono">{e.subject_id}</span>}</td>
                        <td className="small" style={{ wordBreak: 'break-word' }}>{e.note || '—'}</td>
                        <td><button className="ghost small-btn" aria-expanded={openSeq === e.seq} aria-label={`Details of entry ${e.seq}`}
                          onClick={() => setOpenSeq(openSeq === e.seq ? null : e.seq)}>{openSeq === e.seq ? 'Hide' : 'Show'}</button></td>
                      </tr>,
                      openSeq === e.seq && (
                        <tr key={`${e.seq}-d`}><td colSpan={7}>
                          <div className="grid2">
                            <div><div className="small muted">Before</div><pre className="context">{e.before == null ? '(nothing)' : JSON.stringify(e.before, null, 2)}</pre></div>
                            <div><div className="small muted">After</div><pre className="context">{e.after == null ? '(nothing)' : JSON.stringify(e.after, null, 2)}</pre></div>
                          </div>
                          <div className="muted small">Fingerprint <span className="mono">{e.hash}</span></div>
                        </td></tr>
                      ),
                    ];
                  })}
                </tbody>
              </table>
            </div>
            <div className="row">
              <span className="muted small">Showing {entries.length} of {total}</span><div className="spacer" />
              {next != null && <button className="ghost" disabled={!!busy} onClick={() => load(next)}>{busy === 'more' ? 'Loading…' : 'Older entries'}</button>}
            </div>
          </>
        )}
    </Section>
  );
}

// ── page ─────────────────────────────────────────────────────────────────────
export default function HistoryPage() {
  const { ws } = useParams<{ ws: string }>();
  const [tab, setTab] = useState<TabId>('asof');
  const [level, setLevel] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const [stamp, setStamp] = useState(0);            // bump → the visible tab reloads after a correction / retraction
  const [backfill, setBackfill] = useState<{ jobId: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const { ask, dialog } = useConfirm();
  const canReview = level >= LEVEL.reviewer;
  const isAdmin = level >= LEVEL.admin;

  useEffect(() => {
    let live = true;
    getMe().then((me) => { if (live) setLevel(Math.max(0, ...me.roles.map((r) => LEVEL[r] ?? 0))); })
      .catch((e) => toast(errMsg(e), 'err'));
    return () => { live = false; };
  }, []);

  // the backfill runs as a background job: poll it until it is over
  useEffect(() => {
    if (!backfill) return;
    let live = true;
    const stop = startPolling(async () => {
      const j = await api<Job>(`/workspaces/${ws}/jobs/${backfill.jobId}`);
      if (!live || (j.status !== 'done' && j.status !== 'failed')) return;
      setBackfill(null);
      if (j.status === 'failed') toast(`Backfill failed: ${j.error || 'see the server log'}`, 'err');
      else {
        const r = j.result ?? {};
        toast(`Backfill finished: ${r.created ?? 0} facts got a first history entry, ${r.skipped ?? 0} already had one`);
        setStamp((n) => n + 1);
      }
    }, 1500);
    return () => { live = false; stop(); };
  }, [backfill, ws]);

  function startBackfill() {
    ask(<>Create a first history entry for every fact that was approved before history was switched on? Each one is dated at its
      original review time, with the original reviewer. Facts that already have history are skipped, so this is safe to run again.</>, async () => {
      setBusy(true);
      try {
        const r = await post<{ job_id: string }>(`/workspaces/${ws}/temporal/backfill?background=true`);
        setBackfill({ jobId: r.job_id });
        toast('Backfill started', 'info');
      } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(false); }
    }, { yes: 'Backfill history' });
  }

  return (
    <div>
      <h2 style={{ margin: '0 0 4px' }}>History: what was true when, and who decided</h2>
      <p className="muted small page-intro">Every approved fact keeps all of its versions. Look back to any date, see what changed between
        two dates, and follow each decision to the person who made it.</p>
      <div className="seg" role="tablist" aria-label="History views" style={{ maxWidth: 560 }}>
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? 'on' : ''} onClick={() => setTab(id)}>{label}</button>
        ))}
      </div>
      {tab === 'asof' && <AsOfTab ws={ws} onOpen={setSelected} stamp={stamp} />}
      {tab === 'changes' && <ChangesTab ws={ws} onOpen={setSelected} stamp={stamp} />}
      {tab === 'ledger' && <LedgerTab ws={ws} onOpen={setSelected} isAdmin={isAdmin} stamp={stamp} />}
      {isAdmin && (
        <Section title="Backfill history" help="For workspaces that had approved facts before history was switched on: gives each of those facts its first history entry so it shows up on this page.">
          <div className="row">
            <button className="ghost" disabled={busy || !!backfill} onClick={startBackfill}>{backfill ? 'Backfilling…' : 'Backfill history'}</button>
            <span className="hint" role="status">{backfill ? 'Running in the background; you can keep working.' : 'Only needed once. Writes a single ledger entry for the whole run.'}</span>
          </div>
        </Section>
      )}
      {selected && <FactPanel key={selected} ws={ws} elementId={selected} canReview={canReview} onClose={() => setSelected(null)}
        onChanged={() => setStamp((n) => n + 1)} />}
      {dialog}
    </div>
  );
}
