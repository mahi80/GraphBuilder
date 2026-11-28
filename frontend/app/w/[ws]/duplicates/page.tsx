'use client';

// Duplicates: find entities recorded twice, merge them, undo a merge. Contract: docs/features/resolution.md

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ErrorBox, Loading, Modal, Section, useConfirm } from '@/app/admin/ui';
import { toast } from '@/components/Toast';
import { api, getMe, notifyChanged, post } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';

type Side = { id: string; name: string; class_name: string; mentions: number; exists: boolean; evidence?: string[] };
type Pair = {
  id: string; a: Side; b: Side; stage: string; stage_number: number; score: number; status: string; reason: string;
  model_verdict: string; model_confidence: number | null; model_approved: boolean; created_at: string;
};
type Merge = {
  id: string; seq: number; survivor_id: string; survivor_name: string; merged_id: string; merged_name: string;
  stage: string; status: 'active' | 'undone'; actor: string; at: string; undone_by: string; undone_at: string | null;
  edges_moved: number; edges_dropped: number; aliases_added: string[]; mentions_moved: number;
  conflicts: Record<string, { survivor: unknown; merged: unknown }>;
};
type ScanResult = {
  entities?: number; found?: Record<string, number>; proposed?: number; auto_merged?: number; model_same?: number;
  different?: number; notes?: string[];
};
type Summary = {
  pairs: { proposed: number; merged: number; rejected: number; different: number };
  proposed_by_stage: Record<string, number>;
  merges: { active: number; undone: number }; model_approved_waiting: number;
  last_scan: { job_id: string; status: string; at: string; result: ScanResult } | null;
  settings: { auto: number; review: number; model_automerge: boolean; model_confidence: number };
};
type Hit = { id: string; name: string; class_name: string; aliases: string[] };

/**
 * The backend saves a change just after it has answered, so a list fetched in the same instant can still be the
 * old one. Screens here update from the answer itself where they can, and otherwise wait this moment before refetching.
 */
const settle = () => new Promise<void>((ok) => setTimeout(ok, 250));

const LEVEL: Record<string, number> = { viewer: 0, reviewer: 1, editor: 2, admin: 3 };
const STAGE: Record<string, string> = { name: 'same name', embedding: 'similar meaning', model: 'AI check', manual: 'by hand' };
const STAGE_HELP = [
  { n: 1, label: 'Same name', help: 'Names that differ only in case, punctuation, word order or company suffix. Merged automatically.' },
  { n: 2, label: 'Similar meaning', help: 'Names that mean nearly the same. Very close ones are merged, doubtful ones are listed for you.' },
  { n: 3, label: 'AI check', help: 'The AI model looks at each doubtful pair and gives its opinion. Needs "Similar meaning".' },
];
const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString() : '');
const scanRunning = (s: Summary | null) => !!s?.last_scan && !['done', 'failed'].includes(s.last_scan.status);

function scanText(r: ScanResult): string {
  const parts = [`${r.entities ?? 0} entities checked`, `${r.auto_merged ?? 0} merged automatically`, `${r.proposed ?? 0} waiting for you`];
  if (r.different) parts.push(`${r.different} judged different`);
  return parts.join(' · ');
}

function Stat({ n, label, ok }: { n: number; label: string; ok?: boolean }) {
  return <div><div className={`big ${ok ? 'ok' : ''}`}>{n.toLocaleString('en-US')}</div><div className="muted small">{label}</div></div>;
}

/** Search box that lets the user pick one entity of the graph. */
function EntityPicker({ ws, label, value, onPick }: { ws: string; label: string; value: Hit | null; onPick: (h: Hit | null) => void }) {
  const [q, setQ] = useState('');
  const [hits, setHits] = useState<Hit[] | null>(null);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);

  async function search(e: React.FormEvent) {
    e.preventDefault();
    if (!q.trim()) return;
    const mine = ++seq.current;
    setBusy(true);
    try {
      const r = await api<Hit[]>(`/workspaces/${ws}/graph/search?q=${encodeURIComponent(q.trim())}&k=8`);
      if (mine === seq.current) setHits(r);
    } catch (err) { toast(errMsg(err), 'err'); } finally { if (mine === seq.current) setBusy(false); }
  }

  if (value) {
    return (
      <div className="list-row active">
        <div className="row" style={{ margin: 0 }}>
          <div><span className="muted small">{label}</span><br /><b>{value.name}</b> <span className="cls">{value.class_name}</span></div>
          <div className="spacer" />
          <button type="button" className="ghost small-btn" onClick={() => { onPick(null); setHits(null); }}>Change</button>
        </div>
      </div>
    );
  }
  return (
    <div>
      <form onSubmit={search} className="row">
        <input aria-label={`${label}: search by name`} placeholder={`${label}: type a name`} value={q} onChange={(e) => setQ(e.target.value)} />
        <button className="secondary" disabled={busy || !q.trim()}>{busy ? 'Searching…' : 'Search'}</button>
      </form>
      {hits && hits.length === 0 && <p className="muted small">No entity with that name.</p>}
      {hits?.map((h) => (
        <div key={h.id} className="list-row row" style={{ margin: 0 }}>
          <span><b>{h.name}</b> <span className="cls">{h.class_name}</span>
            {h.aliases?.length > 0 && <span className="muted small"> also: {h.aliases.slice(0, 3).join(', ')}</span>}</span>
          <div className="spacer" />
          <button type="button" className="ghost small-btn" aria-label={`Choose ${h.name}`} onClick={() => onPick(h)}>Choose</button>
        </div>
      ))}
    </div>
  );
}

function SideCard({ side, pairId, keep, onKeep, canPick }: { side: Side; pairId: string; keep: boolean; onKeep: () => void; canPick: boolean }) {
  return (
    <div className={`list-row ${keep && canPick ? 'active' : ''}`} style={{ border: keep && canPick ? undefined : '1px solid var(--line)' }}>
      <div><b>{side.name}</b> <span className="cls">{side.class_name}</span></div>
      <div className="muted small">{side.mentions} mention{side.mentions === 1 ? '' : 's'} in documents
        {!side.exists && <span className="warn"> · no longer in the graph</span>}</div>
      {(side.evidence ?? []).length === 0 ? <p className="muted small">No text snippet available.</p>
        : side.evidence!.map((ev, i) => <blockquote key={i} className="small" style={{ margin: '6px 0' }}>{ev}</blockquote>)}
      {canPick && (
        <label className="small row" style={{ margin: '6px 0 0' }}>
          <input type="radio" name={`keep-${pairId}`} checked={keep} onChange={onKeep} /> Keep this name
        </label>
      )}
    </div>
  );
}

export default function DuplicatesPage() {
  const { ws } = useParams<{ ws: string }>();
  const base = `/workspaces/${ws}/resolution`;
  const [level, setLevel] = useState(0);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [err, setErr] = useState('');
  const [classes, setClasses] = useState<string[]>([]);
  // scan form
  const [stages, setStages] = useState<number[]>([1, 2, 3]);
  const [scanClass, setScanClass] = useState('');
  const [autoMerge, setAutoMerge] = useState(true);
  const [starting, setStarting] = useState(false);
  const [watching, setWatching] = useState('');          // job id of the scan this page is waiting for
  // queue
  const [pairs, setPairs] = useState<Pair[] | null>(null);
  const [pairsErr, setPairsErr] = useState('');
  const [stage, setStage] = useState('');
  const [cls, setCls] = useState('');
  const [keep, setKeep] = useState<Record<string, string>>({});
  const [busyPair, setBusyPair] = useState('');
  const [decided, setDecided] = useState<Set<string>>(new Set());   // pairs decided here: never shown again, even by a stale list
  // manual merge
  const [a, setA] = useState<Hit | null>(null);
  const [b, setB] = useState<Hit | null>(null);
  const [survivor, setSurvivor] = useState('');
  const [merging, setMerging] = useState(false);
  // history
  const [merges, setMerges] = useState<Merge[] | null>(null);
  const [mergesErr, setMergesErr] = useState('');
  const [mergeStatus, setMergeStatus] = useState('');
  const [refused, setRefused] = useState<Record<string, string>>({});
  const [undone, setUndone] = useState<{ name: string; reapplied: string[]; notes: string[] } | null>(null);
  const { ask, dialog } = useConfirm();

  const canReview = level >= LEVEL.reviewer;
  const canEdit = level >= LEVEL.editor;

  const loadSummary = useCallback(async () => {
    const s = await api<Summary>(`${base}/summary`);
    setSummary(s); setErr('');
    return s;
  }, [base]);

  const loadPairs = useCallback(async () => {
    const q = new URLSearchParams({ status: 'proposed', limit: '100' });
    if (stage) q.set('stage', stage);
    if (cls) q.set('class_name', cls);
    try { setPairs((await api<{ pairs: Pair[] }>(`${base}/pairs?${q}`)).pairs); setPairsErr(''); }
    catch (e) { setPairsErr(errMsg(e)); }
  }, [base, stage, cls]);

  const loadMerges = useCallback(async () => {
    try {
      setMerges((await api<{ merges: Merge[] }>(`${base}/merges?limit=100${mergeStatus ? `&status=${mergeStatus}` : ''}`)).merges);
      setMergesErr('');
    } catch (e) { setMergesErr(errMsg(e)); }
  }, [base, mergeStatus]);

  const refreshAll = useCallback(async () => {
    await Promise.all([loadSummary().catch((e) => setErr(errMsg(e))), loadPairs(), loadMerges()]);
  }, [loadSummary, loadPairs, loadMerges]);

  useEffect(() => {
    getMe().then((m) => setLevel(Math.max(0, ...m.roles.map((r) => LEVEL[r] ?? 0)))).catch(() => setLevel(0));
    api(`/workspaces/${ws}/ontology`).then((r) => setClasses(r.ontology.classes.map((c: { name: string }) => c.name).sort()))
      .catch(() => {});
  }, [ws]);
  useEffect(() => { loadSummary().then((s) => { if (scanRunning(s)) setWatching(s.last_scan!.job_id); }).catch((e) => setErr(errMsg(e))); }, [loadSummary]);
  useEffect(() => { loadPairs(); }, [loadPairs]);
  useEffect(() => { loadMerges(); }, [loadMerges]);

  // while a scan runs: poll the summary until that job is finished
  useEffect(() => {
    if (!watching) return;
    const stop = startPolling(async () => {
      const s = await loadSummary();
      const last = s.last_scan;
      if (!last || last.job_id !== watching || !['done', 'failed'].includes(last.status)) return;
      setWatching('');
      if (last.status === 'failed') toast('The scan failed. See Monitor for details, then try again.', 'err');
      else toast(`Scan finished: ${scanText(last.result)}`);
      loadPairs(); loadMerges(); notifyChanged();
    }, 1500);
    return stop;
  }, [watching, loadSummary, loadPairs, loadMerges]);

  function toggleStage(n: number) {
    setStages((cur) => {
      let next = cur.includes(n) ? cur.filter((x) => x !== n) : [...cur, n];
      if (!next.includes(2)) next = next.filter((x) => x !== 3);       // stage 3 needs stage 2
      return next.sort();
    });
  }

  async function startScan() {
    setStarting(true);
    try {
      const r = await post<{ job_id: string }>(`${base}/scan`, { stages, class_name: scanClass || null, auto_merge: autoMerge });
      setWatching(r.job_id);
      toast('Looking for duplicates…', 'info');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setStarting(false); }
  }

  const defaultKeep = (p: Pair) => {
    const [x, y] = [p.a, p.b];
    if (x.mentions !== y.mentions) return x.mentions > y.mentions ? x.id : y.id;
    return x.name.length >= y.name.length ? x.id : y.id;
  };

  async function decide(p: Pair, same: boolean) {
    setBusyPair(p.id);
    try {
      if (same) {
        const m = await post<Merge>(`${base}/pairs/${p.id}/merge`, { survivor_id: keep[p.id] ?? defaultKeep(p) });
        toast(`Merged "${m.merged_name}" into "${m.survivor_name}"`);
      } else {
        await post(`${base}/pairs/${p.id}/reject`, {});
        toast(`Kept apart: ${p.a.name} / ${p.b.name}`, 'info');
      }
      setDecided((d) => new Set(d).add(p.id));
      await settle(); await refreshAll(); notifyChanged();
    } catch (e) { toast(errMsg(e), 'err'); loadPairs(); } finally { setBusyPair(''); }
  }

  async function manualMerge() {
    if (!a || !b) return;
    setMerging(true);
    try {
      const m = await post<Merge>(`${base}/merge`, { a_id: a.id, b_id: b.id, survivor_id: survivor || null });
      toast(`Merged "${m.merged_name}" into "${m.survivor_name}"`);
      setA(null); setB(null); setSurvivor('');
      await settle(); await refreshAll(); notifyChanged();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setMerging(false); }
  }

  async function undo(m: Merge) {
    try {
      const r = await post<{ reapplied: string[]; notes: string[] }>(`${base}/merges/${m.id}/undo`);
      setRefused((x) => { const n = { ...x }; delete n[m.id]; return n; });
      toast(`"${m.merged_name}" is a separate entity again`);
      if (r.reapplied.length || r.notes.length) setUndone({ name: m.merged_name, reapplied: r.reapplied, notes: r.notes });
      setMerges((ms) => ms?.map((x) => (x.id === m.id ? { ...x, status: 'undone' as const } : x)) ?? ms);
      await settle(); await refreshAll(); notifyChanged();
    } catch (e) {
      // e.g. "'A' was itself merged into 'D' later; undo that merge first (merge <id>)": keep it visible on the row
      setRefused((x) => ({ ...x, [m.id]: errMsg(e) }));
      toast(errMsg(e), 'err');
    }
  }

  if (err && !summary) return <ErrorBox text={err} onRetry={() => { refreshAll(); }} />;
  if (!summary) return <Loading what="Loading duplicates" />;
  const running = !!watching || scanRunning(summary);
  const last = summary.last_scan;
  const queue = pairs?.filter((p) => !decided.has(p.id)) ?? null;

  return (
    <div>
      <p className="page-intro muted">The same company, person or document is often written in several ways. Here you find those
        duplicates, merge them into one entity, and take a merge back if it was wrong.</p>

      <Section title="Duplicates: merge the same thing recorded twice" help="Where things stand in this workspace.">
        <div className="est-grid">
          <Stat n={summary.pairs.proposed} label="pairs waiting for you" />
          <Stat n={summary.model_approved_waiting} label="of those, the AI says: same" />
          <Stat n={summary.merges.active} label="merges in effect" ok />
          <Stat n={summary.merges.undone} label="merges undone" />
          <Stat n={summary.pairs.different} label="pairs kept apart" />
          <Stat n={summary.pairs.rejected} label="pairs closed by the system" />
        </div>
        <p className="hint">Names are merged without asking when they are at least {Math.round(summary.settings.auto * 100)}% similar;
          from {Math.round(summary.settings.review * 100)}% they are shown to you.
          {summary.settings.model_automerge ? ' Pairs the AI is sure about are merged automatically.' : ' The AI only gives an opinion; a person decides.'}</p>
      </Section>

      <div className="grid2">
        <Section title="Find duplicates" help="Checks the entities in the graph. Sure matches are merged; doubtful ones go to the list below.">
          {canEdit ? (
            <>
              <fieldset style={{ border: 0, padding: 0, margin: '0 0 8px' }}>
                <legend className="small muted">What to check</legend>
                {STAGE_HELP.map((s) => (
                  <label key={s.n} className="row" style={{ alignItems: 'flex-start' }}>
                    <input type="checkbox" checked={stages.includes(s.n)} disabled={running || (s.n === 3 && !stages.includes(2))}
                      onChange={() => toggleStage(s.n)} style={{ marginTop: 3 }} />
                    <span><b>{s.label}</b><br /><span className="hint">{s.help}</span></span>
                  </label>
                ))}
              </fieldset>
              <div className="row wrap">
                <label>Only this kind of entity{' '}
                  <select value={scanClass} onChange={(e) => setScanClass(e.target.value)} disabled={running}>
                    <option value="">all kinds</option>{classes.map((c) => <option key={c}>{c}</option>)}
                  </select></label>
                <label><input type="checkbox" checked={autoMerge} disabled={running} onChange={(e) => setAutoMerge(e.target.checked)} />{' '}
                  Merge sure matches automatically</label>
              </div>
              {!autoMerge && <p className="hint">Nothing will be merged: every match is listed for you to decide.</p>}
              <div className="row">
                <button onClick={startScan} disabled={running || starting || stages.length === 0}>
                  {running ? 'Looking for duplicates…' : starting ? 'Starting…' : 'Find duplicates'}</button>
                {stages.length === 0 && <span className="hint">Choose at least one check.</span>}
              </div>
            </>
          ) : <p className="muted small">Only editors can start a search for duplicates.</p>}
          {running && <div aria-live="polite"><Loading what="Comparing entities. You can keep working; this list refreshes by itself" /></div>}
        </Section>

        <Section title="Last search" help="Result of the most recent search for duplicates.">
          {!last ? <p className="muted small">No search has been run yet.</p> : (
            <>
              <p style={{ margin: '4px 0' }}>
                <span className={`pill ${last.status === 'done' ? 'done' : last.status === 'failed' ? 'failed' : 'running'}`}>
                  {last.status === 'done' ? 'finished' : last.status === 'failed' ? 'failed' : 'running'}</span>{' '}
                <span className="muted small">{when(last.at)}</span></p>
              {last.status === 'done' && <p style={{ margin: '4px 0' }}>{scanText(last.result)}</p>}
              {last.status === 'done' && last.result.found && Object.keys(last.result.found).length > 0 && (
                <p className="muted small">Found by: {Object.entries(last.result.found).map(([k, v]) => `${STAGE[k] ?? k} ${v}`).join(' · ')}</p>)}
              {(last.result.notes ?? []).map((n) => <p key={n} className="warn small">{n}</p>)}
            </>
          )}
        </Section>
      </div>

      <Section title={`Review queue${queue ? ` (${queue.length})` : ''}`}
        help="Each row is two entries that may be the same thing. Read the snippets, then choose: same or different."
        right={<>
          <select aria-label="Filter by how the pair was found" value={stage} onChange={(e) => setStage(e.target.value)}>
            <option value="">found any way</option>
            {['name', 'embedding', 'model', 'manual'].map((s) => <option key={s} value={s}>{STAGE[s]}</option>)}
          </select>
          <select aria-label="Filter by kind of entity" value={cls} onChange={(e) => setCls(e.target.value)}>
            <option value="">all kinds</option>{classes.map((c) => <option key={c}>{c}</option>)}
          </select>
        </>}>
        {pairsErr ? <ErrorBox text={pairsErr} onRetry={loadPairs} /> : !queue ? <Loading what="Loading pairs" />
          : queue.length === 0 ? (
            <div className="empty">{summary.pairs.proposed > 0 ? 'No pairs match these filters.'
              : last ? 'Nothing to review. All doubtful pairs have been decided.' : 'Nothing to review yet. Run "Find duplicates" first.'}</div>
          ) : queue.map((p) => {
            const chosen = keep[p.id] ?? defaultKeep(p);
            const busy = busyPair === p.id;
            return (
              <div key={p.id} className="map-table">
                <div className="toolbar small">
                  <span className="pill">{STAGE[p.stage] ?? p.stage}</span>
                  <span title="How similar the two entries are">{Math.round(p.score * 100)}% similar</span>
                  {p.model_verdict && (
                    <span className={`pill ${p.model_verdict === 'same' ? 'done' : p.model_verdict === 'different' ? 'failed' : 'warn'}`}>
                      AI says: {p.model_verdict === 'unsure' ? 'not sure' : p.model_verdict}
                      {p.model_confidence != null && ` (${Math.round(p.model_confidence * 100)}% sure)`}</span>)}
                  <div className="spacer" />
                  <span className="muted">{when(p.created_at)}</span>
                </div>
                <div className="grid2" style={{ gap: 10 }}>
                  <SideCard side={p.a} pairId={p.id} keep={chosen === p.a.id} canPick={canReview} onKeep={() => setKeep((k) => ({ ...k, [p.id]: p.a.id }))} />
                  <SideCard side={p.b} pairId={p.id} keep={chosen === p.b.id} canPick={canReview} onKeep={() => setKeep((k) => ({ ...k, [p.id]: p.b.id }))} />
                </div>
                {p.reason && <p className="small" style={{ margin: '8px 0 4px' }}><b>Why it was proposed:</b> {p.reason}</p>}
                {canReview && (
                  <div className="row">
                    <button disabled={busy || !p.a.exists || !p.b.exists} onClick={() => decide(p, true)}
                      title={p.a.exists && p.b.exists ? '' : 'One of the two is no longer in the graph'}>
                      {busy ? 'Working…' : 'Same: merge'}</button>
                    <button className="ghost" disabled={busy} onClick={() => decide(p, false)}>Different</button>
                    <span className="hint">The other name is kept as an alias. &ldquo;Different&rdquo; pairs are never proposed again.</span>
                  </div>
                )}
              </div>
            );
          })}
      </Section>

      {canReview && (
        <Section title="Merge two entities by hand" help="For duplicates the search cannot find, such as a translated name. Both must be of the same or a related kind.">
          <div className="grid2">
            <EntityPicker ws={ws} label="First entity" value={a} onPick={(h) => { setA(h); setSurvivor(''); }} />
            <EntityPicker ws={ws} label="Second entity" value={b} onPick={(h) => { setB(h); setSurvivor(''); }} />
          </div>
          {a && b && a.id === b.id && <p className="warn small">You chose the same entity twice.</p>}
          <div className="row wrap">
            <label>Name to keep{' '}
              <select value={survivor} onChange={(e) => setSurvivor(e.target.value)} disabled={!a || !b}>
                <option value="">choose automatically (the one mentioned more often)</option>
                {a && <option value={a.id}>{a.name}</option>}
                {b && b.id !== a?.id && <option value={b.id}>{b.name}</option>}
              </select></label>
            <button disabled={!a || !b || a.id === b.id || merging}
              onClick={() => ask(<>Merge <b>{a!.name}</b> and <b>{b!.name}</b> into one entity? All their relations and evidence are combined.
                You can undo this under &ldquo;Merges&rdquo;.</>, manualMerge, { yes: 'Merge' })}>
              {merging ? 'Merging…' : 'Merge'}</button>
          </div>
        </Section>
      )}

      <Section title="Merges" help="Every merge, newest first. Undo puts the merged entity back with its relations and evidence."
        right={<select aria-label="Filter merges" value={mergeStatus} onChange={(e) => setMergeStatus(e.target.value)}>
          <option value="">all merges</option><option value="active">in effect</option><option value="undone">undone</option></select>}>
        {mergesErr ? <ErrorBox text={mergesErr} onRetry={loadMerges} /> : !merges ? <Loading what="Loading merges" />
          : merges.length === 0 ? <div className="empty">No merges yet.</div> : (
            <div style={{ overflowX: 'auto' }}>
              <table className="tbl">
                <thead><tr><th>Kept</th><th>Merged into it</th><th>How</th><th>What moved</th><th>By</th><th>Status</th><th></th></tr></thead>
                <tbody>
                  {merges.map((m) => {
                    const conflicts = Object.entries(m.conflicts ?? {});
                    return (
                      <tr key={m.id}>
                        <td><b>{m.survivor_name}</b></td>
                        <td>{m.merged_name}
                          {refused[m.id] && <div className="error small" role="alert" style={{ margin: '4px 0' }}>Cannot undo yet: {refused[m.id]}</div>}</td>
                        <td><span className="pill">{STAGE[m.stage] ?? m.stage}</span></td>
                        <td className="small">{m.edges_moved} relation{m.edges_moved === 1 ? '' : 's'}, {m.mentions_moved} mention{m.mentions_moved === 1 ? '' : 's'}
                          {m.edges_dropped > 0 && `, ${m.edges_dropped} dropped`}
                          {conflicts.length > 0 && (
                            <div className="warn" title={conflicts.map(([k, v]) => `${k}: kept "${String(v.survivor)}", other was "${String(v.merged)}"`).join('\n')}>
                              {conflicts.length} differing value{conflicts.length === 1 ? '' : 's'}: {conflicts.map(([k]) => k).join(', ')}</div>)}</td>
                        <td className="small">{m.actor}<div className="muted">{when(m.at)}</div></td>
                        <td>{m.status === 'active' ? <span className="pill done">in effect</span>
                          : <span className="pill" title={`${m.undone_by} ${when(m.undone_at)}`}>undone</span>}</td>
                        <td className="row-actions">
                          {canReview && m.status === 'active' && (
                            <button className="ghost small-btn" aria-label={`Undo merge of ${m.merged_name} into ${m.survivor_name}`}
                              onClick={() => ask(<>Undo this merge? <b>{m.merged_name}</b> becomes a separate entity again, with its relations and
                                evidence. The pair is then marked &ldquo;different&rdquo; so a search does not merge it again.</>,
                              () => undo(m), { yes: 'Undo merge' })}>Undo</button>)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
      </Section>

      {undone && (
        <Modal title="Merge undone" onClose={() => setUndone(null)}>
          <p><b>{undone.name}</b> is a separate entity again.</p>
          {undone.reapplied.length > 0 && <p className="small">{undone.reapplied.length} later merge{undone.reapplied.length === 1 ? ' was' : 's were'} taken
            back and applied again so the result stays consistent.</p>}
          {undone.notes.length > 0 && <><h4>Good to know</h4><ul className="small">{undone.notes.map((n) => <li key={n}>{n}</li>)}</ul></>}
          <div className="row"><div className="spacer" /><button onClick={() => setUndone(null)}>OK</button></div>
        </Modal>
      )}
      {dialog}
    </div>
  );
}
