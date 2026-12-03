'use client';

// Rules and conflicts: derived facts, conflicts, built-in ontology packs, unknown terms. Contract: docs/features/reasoning.md

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import { CopyBox, ErrorBox, Loading, Modal, Section, useConfirm } from '@/app/admin/ui';
import { toast } from '@/components/Toast';
import { api, getMe, Job, notifyChanged, post } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';

const LEVEL: Record<string, number> = { viewer: 0, reviewer: 1, editor: 2, admin: 3 };
const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString() : '');
const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`;

/**
 * The backend saves a change just after it has answered, so a list fetched in the same instant can still be the
 * old one. Screens here update from the answer itself where they can, and otherwise wait this moment before refetching.
 */
const settle = () => new Promise<void>((ok) => setTimeout(ok, 250));

/**
 * Wait for a background job: `watch(jobId)` resolves with the finished job. Polling uses startPolling and
 * stops when the page is left.
 */
function useJobs(ws: string) {
  const stops = useRef(new Set<() => void>());
  useEffect(() => { const s = stops.current; return () => { s.forEach((stop) => stop()); s.clear(); }; }, []);
  return useCallback((jobId: string) => new Promise<Job>((resolve, reject) => {
    let misses = 0;
    const stop = startPolling(async () => {
      let j: Job;
      try { j = await api<Job>(`/workspaces/${ws}/jobs/${jobId}`); misses = 0; }
      catch (e) {
        if (++misses >= 5) { stop(); stops.current.delete(stop); reject(e); }
        throw e;
      }
      if (j.status !== 'done' && j.status !== 'failed') return;
      stop(); stops.current.delete(stop);
      if (j.status === 'failed') reject(new Error((j.error || 'The job failed').split('\n')[0])); else resolve(j);
    }, 1000);
    stops.current.add(stop);
  }), [ws]);
}

// ───────────────────────────────────────── rules ─────────────────────────────────────────
type Status = {
  enabled: boolean; rules: number; max_derived: number; temporal: boolean;
  derived: { active: number; retracted: number }; conflicts: Record<string, number>;
  last_run: Record<string, unknown> | null; last_scan: Record<string, unknown> | null;
};
type Rule = { id: string; kind: string; relation: string; text: string };
type Finding = { severity: string; code: string; message: string; term: string };
type Explanation = { rule: string; rule_text: string; because: string[]; text: string };
type Derived = {
  id?: string; edge_id: string; source_name: string; relation: string; target_name: string; rule: string;
  status?: string; retract_reason?: string; derived_at?: string; explanation: Explanation;
};
type RunResult = {
  dry_run: boolean; rules: number; asserted_facts: number; derived_total: number; added: number; retracted: number;
  unchanged: number; blocked: number; capped: string | null; warning?: string; truncated: boolean; write_errors: number;
  by_rule: Record<string, number>; sample: Derived[];
  retract_sample: { fact: string; reason: string }[]; blocked_sample: { fact: string; rule: string; reason: string }[];
};
const RULE_KIND: Record<string, string> = { transitive: 'passes along', symmetric: 'works both ways', inverse: 'reverse of',
  sub_relation: 'special case of', chain: 'chain' };

function RunSummary({ r }: { r: RunResult }) {
  return (
    <div className="preflight" aria-live="polite">
      <b>{r.dry_run ? 'Preview: nothing was changed' : 'Run finished'}</b>
      <p style={{ margin: '4px 0' }}>From {plural(r.asserted_facts, 'approved fact')} and {plural(r.rules, 'rule')}:{' '}
        <b>{plural(r.added, 'new derived fact')}</b>{r.dry_run ? ' would be added' : ' added'},{' '}
        {r.retracted} {r.dry_run ? 'would be ' : ''}removed, {r.unchanged} unchanged, {r.blocked} held back.</p>
      {r.warning && <p className="warn small">{r.warning}</p>}
      {r.truncated && <p className="warn small">The graph is larger than one run can read, so this result is incomplete.</p>}
      {r.write_errors > 0 && <p className="warn small">{plural(r.write_errors, 'fact')} could not be written to the graph.</p>}
      {r.sample.length > 0 && <>
        <h4>Examples{r.derived_total > r.sample.length ? ` (${r.sample.length} of ${r.derived_total})` : ''}</h4>
        <ul className="small">{r.sample.map((d) => (
          <li key={d.edge_id}><b>{d.source_name} {d.relation} {d.target_name}</b>
            <span className="muted"> because {d.explanation.because.join(' and ')}</span></li>))}</ul>
      </>}
      {r.blocked_sample.length > 0 && <>
        <h4>Held back because they contradict an approved fact</h4>
        <ul className="small">{r.blocked_sample.map((x, i) => <li key={i}><b>{x.fact}</b>: {x.reason}</li>)}</ul>
      </>}
      {r.retract_sample.length > 0 && <>
        <h4>{r.dry_run ? 'Would be removed' : 'Removed'}</h4>
        <ul className="small">{r.retract_sample.map((x, i) => <li key={i}><b>{x.fact}</b>: {x.reason}</li>)}</ul>
      </>}
    </div>
  );
}

function RulesTab({ ws, level }: { ws: string; level: number }) {
  const base = `/workspaces/${ws}/reasoning`;
  const [status, setStatus] = useState<Status | null>(null);
  const [rules, setRules] = useState<{ rules: Rule[]; findings: Finding[]; ontology_version: number } | null>(null);
  const [err, setErr] = useState('');
  const [facts, setFacts] = useState<{ items: Derived[]; truncated: boolean } | null>(null);
  const [factsErr, setFactsErr] = useState('');
  const [factStatus, setFactStatus] = useState('active');
  const [ruleFilter, setRuleFilter] = useState('');
  const [busy, setBusy] = useState('');
  const [result, setResult] = useState<RunResult | null>(null);
  const watch = useJobs(ws);
  const { ask, dialog } = useConfirm();
  const canEdit = level >= LEVEL.editor;

  const load = useCallback(async () => {
    try {
      const [s, r] = await Promise.all([api<Status>(`${base}/status`), api<{ rules: Rule[]; findings: Finding[]; ontology_version: number }>(`${base}/rules`)]);
      setStatus(s); setRules(r); setErr('');
    } catch (e) { setErr(errMsg(e)); }
  }, [base]);
  const loadFacts = useCallback(async () => {
    const q = new URLSearchParams({ status: factStatus, limit: '200' });
    if (ruleFilter) q.set('rule', ruleFilter);
    try { setFacts(await api(`${base}/derived?${q}`)); setFactsErr(''); } catch (e) { setFactsErr(errMsg(e)); }
  }, [base, factStatus, ruleFilter]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => { loadFacts(); }, [loadFacts]);

  async function run(dryRun: boolean) {
    setBusy(dryRun ? 'preview' : 'run');
    try {
      const r = await post<{ job_id: string }>(`${base}/run`, { dry_run: dryRun, enable: !dryRun && !status?.enabled });
      const job = await watch(r.job_id);
      setResult(job.result as RunResult);
      if (!dryRun) { toast(`Derived facts updated: ${job.result.added} added, ${job.result.retracted} removed`); notifyChanged(); }
      await Promise.all([load(), loadFacts()]);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function removeAll() {
    try {
      const r = await api<{ retracted: number; edges_deleted: number }>(`${base}/derived`, { method: 'DELETE' });
      toast(`Removed ${plural(r.retracted, 'derived fact')}`);
      setResult(null); notifyChanged();
      await settle(); await Promise.all([load(), loadFacts()]);
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!status || !rules) return <Loading what="Loading rules" />;

  return (
    <div>
      <div className="grid2">
        <Section title="Automatic derivation" help="Rules let the graph work out facts that follow from the approved ones, for example: a wheel is part of a car, the car is part of a fleet, so the wheel is part of the fleet.">
          <p style={{ margin: '4px 0' }}>{status.enabled ? <span className="pill done">on</span> : <span className="pill">off</span>}{' '}
            {plural(status.rules, 'rule')} · {plural(status.derived.active, 'derived fact')} in the graph</p>
          {!status.enabled && <p className="hint">Derivation is off for this installation. An administrator turns it on with the setting{' '}
            <code>GB_REASONING=on</code>. Until then you can preview what the rules would add, or run them once by hand.</p>}
          {canEdit ? (
            <div className="row wrap">
              <button className="secondary" disabled={!!busy || status.rules === 0} onClick={() => run(true)}>
                {busy === 'preview' ? 'Working out…' : 'Preview'}</button>
              <button disabled={!!busy || status.rules === 0}
                onClick={() => (status.enabled ? run(false) : ask(<>Derivation is switched off. Run the rules <b>this once</b> and write the
                  derived facts to the graph? Approved facts are never changed.</>, () => run(false), { yes: 'Run once' }))}>
                {busy === 'run' ? 'Running…' : 'Run'}</button>
              <span className="hint">Preview changes nothing. Run writes the derived facts.</span>
            </div>
          ) : <p className="muted small">Only editors can preview or run the rules.</p>}
          {status.rules === 0 && <p className="hint">This ontology has no rules yet. Mark a relation as transitive, symmetric, inverse or a
            special case of another on the Ontology tab, or import a pack on the &ldquo;Ontology packs&rdquo; tab.</p>}
          {busy && <div aria-live="polite"><Loading what="Applying the rules" /></div>}
          {result && !busy && <RunSummary r={result} />}
        </Section>

        <Section title={`Rules (${rules.rules.length})`} help={`What the ontology (version ${rules.ontology_version}) allows the graph to conclude.`}>
          {rules.rules.length === 0 ? <p className="muted small">No rules.</p> : (
            <ul className="checklist" style={{ maxHeight: 340, overflow: 'auto' }}>{rules.rules.map((r) => (
              <li key={r.id} style={{ padding: '6px 0' }}><div>{r.text}</div><span className="pill" title={r.id}>{RULE_KIND[r.kind] ?? r.kind}</span></li>))}
            </ul>)}
          {rules.findings.length > 0 && <>
            <h4>Things to check in the ontology</h4>
            <ul className="small">{rules.findings.map((f, i) => (
              <li key={i} className={f.severity === 'error' ? 'err-small' : 'warn'}>{f.message}</li>))}</ul>
          </>}
        </Section>
      </div>

      <Section title="Derived facts" help="Facts the rules worked out, each with the rule and the approved facts it rests on."
        right={<>
          <select aria-label="Filter by rule" value={ruleFilter} onChange={(e) => setRuleFilter(e.target.value)}>
            <option value="">all rules</option>{rules.rules.map((r) => <option key={r.id} value={r.id}>{r.text}</option>)}
          </select>
          <select aria-label="Filter by status" value={factStatus} onChange={(e) => setFactStatus(e.target.value)}>
            <option value="active">in the graph</option><option value="retracted">removed</option><option value="">both</option>
          </select>
          {level >= LEVEL.admin && (
            <button className="danger" disabled={!!busy || status.derived.active === 0}
              onClick={() => ask(<>Remove all <b>{plural(status.derived.active, 'derived fact')}</b> from the graph? Approved facts stay. You can
                derive them again with &ldquo;Run&rdquo;.</>, removeAll, { yes: 'Remove all', danger: true })}>Remove all derived facts</button>)}
        </>}>
        {factsErr ? <ErrorBox text={factsErr} onRetry={loadFacts} /> : !facts ? <Loading what="Loading derived facts" />
          : facts.items.length === 0 ? (
            <div className="empty">{factStatus === 'active' ? 'No derived facts yet. Use "Preview" to see what the rules would add.' : 'Nothing here.'}</div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table className="tbl">
                <thead><tr><th>Fact</th><th>Why</th><th>Rule</th><th>Status</th><th>When</th></tr></thead>
                <tbody>{facts.items.map((d) => (
                  <tr key={d.id ?? d.edge_id}>
                    <td><b>{d.source_name}</b> <span className="rel">{d.relation}</span> <b>{d.target_name}</b></td>
                    <td className="small">{d.explanation.because.length
                      ? <ul style={{ margin: 0, paddingLeft: 16 }}>{d.explanation.because.map((b, i) => <li key={i}>{b}</li>)}</ul>
                      : <span className="muted">supporting facts are no longer available</span>}</td>
                    <td className="small muted">{d.explanation.rule_text || d.rule}</td>
                    <td>{d.status === 'retracted'
                      ? <><span className="pill">removed</span>{d.retract_reason && <div className="muted small">{d.retract_reason}</div>}</>
                      : <span className="pill done">in the graph</span>}</td>
                    <td className="small muted">{when(d.derived_at)}</td>
                  </tr>))}
                </tbody>
              </table>
              {facts.truncated && <p className="hint">Only the first 200 are shown. Filter by rule to see others.</p>}
            </div>
          )}
      </Section>
      {dialog}
    </div>
  );
}

// ───────────────────────────────────────── conflicts ─────────────────────────────────────────
type Evidence = { candidate_id: string; document_id: string; evidence: string };
type CFact = {
  label: string; type: 'edge' | 'typing' | 'ontology';
  relation?: string; source_name?: string; source_class?: string; target_name?: string; target_class?: string;
  name?: string; class_name?: string; term?: string; term_kind?: string; field?: string; code?: string; severity?: string;
  derived?: boolean; confidence?: number; evidence?: Evidence[]; periods?: { valid_from: string | null; valid_to: string | null }[];
};
type Action = {
  retracted_edges?: string[]; reject_candidates?: string[]; asserted_edges?: string[]; todo?: string[];
  recorded_in?: string; periods?: Record<string, { valid_from?: string | null; valid_to?: string | null }>;
};
type Conflict = {
  id: string; kind: string; status: string; summary: string; facts: CFact[]; choices: string[];
  resolution: string; action: Action; note: string; resolved_by: string; resolved_at: string | null; last_seen_at: string;
};
const KIND: Record<string, string> = { functional: 'only one allowed', temporal_overlap: 'overlapping periods',
  disjoint_classes: 'cannot be both', asymmetric: 'cannot go both ways', irreflexive: 'points at itself',
  derived_vs_asserted: 'derived against approved', ontology: 'ontology problem' };
const CSTATUS: Record<string, string> = { open: 'open', resolved: 'decided', ignored: 'ignored', cleared: 'gone by itself' };

function factText(f: CFact): string {
  if (f.type === 'edge') return `${f.source_name} ${f.relation} ${f.target_name}`;
  if (f.type === 'typing') return `${f.name} is a ${f.class_name}`;
  return `${f.term_kind ?? 'term'} "${f.term}"${f.field ? ` (${f.field})` : ''}`;
}
const byLabel = (c: Conflict, label: string) => c.facts.find((f) => f.label === label);

/** What a choice means, in the words of the contract: derived facts are removed, approved facts are not. */
function choiceText(c: Conflict, choice: string): { title: string; effect: string } {
  const fate = (f: CFact | undefined) => !f ? ''
    : f.derived ? `"${factText(f)}" was derived by a rule, so it is removed from the graph.`
      : `"${factText(f)}" is an approved fact, so it is NOT deleted automatically: you get the review items to reject.`;
  const a = byLabel(c, 'A'); const b = byLabel(c, 'B');
  switch (choice) {
    case 'keep_a': return { title: `Keep A${a ? `: ${factText(a)}` : ''}`, effect: fate(b) };
    case 'keep_b': return { title: `Keep B${b ? `: ${factText(b)}` : ''}`, effect: fate(a) };
    case 'keep_both': return { title: 'Keep both', effect: 'Both are right, at different times. Nothing changes in the graph. The periods you enter are recorded with the decision but not written to the facts.' };
    case 'remove': return { title: `Remove${c.facts[0] ? `: ${factText(c.facts[0])}` : ''}`, effect: fate(c.facts[0]) };
    default: return { title: 'Ignore', effect: 'Nothing changes. The conflict is hidden from the open list.' };
  }
}

function ActionBox({ action }: { action: Action }) {
  const retracted = action.retracted_edges?.length ?? 0;
  const periods = Object.entries(action.periods ?? {});
  return (
    <div className="small">
      {retracted > 0 && <p className="ok">{plural(retracted, 'derived fact')} removed from the graph.</p>}
      {(action.todo ?? []).length > 0 && (
        <div className="banner warn-banner" style={{ display: 'block' }}>
          <b>Still to do by a person</b>
          <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>{action.todo!.map((t) => <li key={t}>{t}</li>)}</ul>
          {(action.reject_candidates ?? []).length > 0 && <p style={{ margin: '4px 0 0' }}>Review items to reject:{' '}
            {action.reject_candidates!.map((id) => <code key={id} style={{ marginRight: 6 }}>{id}</code>)}</p>}
        </div>)}
      {periods.length > 0 && <p>Periods to apply by hand: {periods.map(([k, p]) => `${k}: ${p.valid_from ?? 'open'} to ${p.valid_to ?? 'open'}`).join('; ')}</p>}
      {retracted === 0 && !(action.todo ?? []).length && periods.length === 0 && <p className="muted">Nothing was changed in the graph.</p>}
      {action.recorded_in && <p className="muted">Recorded in the {action.recorded_in === 'ledger' ? 'decision ledger' : 'audit log'}.</p>}
    </div>
  );
}

function ResolveDialog({ ws, conflict, onClose, onDone }: { ws: string; conflict: Conflict; onClose: () => void; onDone: (c: Conflict) => void }) {
  const [choice, setChoice] = useState(conflict.choices[0] ?? 'ignore');
  const [note, setNote] = useState('');
  const [periods, setPeriods] = useState<Record<string, { valid_from: string; valid_to: string }>>({});
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<Conflict | null>(null);
  const setP = (label: string, k: 'valid_from' | 'valid_to', v: string) =>
    setPeriods((p) => ({ ...p, [label]: { ...(p[label] ?? { valid_from: '', valid_to: '' }), [k]: v } }));

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    const body: Record<string, unknown> = { choice, note };
    if (choice === 'keep_both') {
      body.periods = Object.fromEntries(Object.entries(periods).filter(([, p]) => p.valid_from || p.valid_to)
        .map(([k, p]) => [k, { valid_from: p.valid_from || null, valid_to: p.valid_to || null }]));
    }
    try {
      const saved = await post<Conflict>(`/workspaces/${ws}/reasoning/conflicts/${conflict.id}/resolve`, body);
      setDone(saved); toast('Decision recorded'); onDone(saved); notifyChanged();
    } catch (err) { toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  if (done) {
    return (
      <Modal title="Decision recorded" onClose={onClose}>
        <p>{choiceText(conflict, done.resolution || choice).title}</p>
        <h4>What happened</h4>
        <ActionBox action={done.action ?? {}} />
        <div className="row"><div className="spacer" /><button onClick={onClose}>Close</button></div>
      </Modal>
    );
  }
  return (
    <Modal title="Decide this conflict" onClose={() => { if (!busy) onClose(); }}>
      <p>{conflict.summary}</p>
      <form onSubmit={submit}>
        <fieldset style={{ border: 0, padding: 0, margin: 0 }}>
          <legend className="small muted">Your decision</legend>
          {conflict.choices.map((c) => {
            const t = choiceText(conflict, c);
            return (
              <label key={c} className={`list-row row ${choice === c ? 'active' : ''}`} style={{ alignItems: 'flex-start', margin: '4px 0' }}>
                <input type="radio" name="choice" value={c} checked={choice === c} onChange={() => setChoice(c)} style={{ marginTop: 3 }} />
                <span><b>{t.title}</b><br /><span className="small muted">{t.effect}</span></span>
              </label>
            );
          })}
        </fieldset>
        {choice === 'keep_both' && conflict.facts.filter((f) => f.type === 'edge').map((f) => (
          <div key={f.label} className="row wrap small">
            <span style={{ minWidth: 200 }}><b>{f.label}</b> {factText(f)}</span>
            <label>valid from <input type="date" value={periods[f.label]?.valid_from ?? ''} onChange={(e) => setP(f.label, 'valid_from', e.target.value)} /></label>
            <label>until <input type="date" value={periods[f.label]?.valid_to ?? ''} onChange={(e) => setP(f.label, 'valid_to', e.target.value)} /></label>
          </div>
        ))}
        <label className="small">Note (optional)
          <textarea rows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} placeholder="Why you decided this way" /></label>
        <div className="row">
          <div className="spacer" />
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>Cancel</button>
          <button disabled={busy}>{busy ? 'Saving…' : 'Record decision'}</button>
        </div>
      </form>
    </Modal>
  );
}

function ConflictsTab({ ws, level }: { ws: string; level: number }) {
  const base = `/workspaces/${ws}/reasoning`;
  const [items, setItems] = useState<{ items: Conflict[]; truncated: boolean } | null>(null);
  const [err, setErr] = useState('');
  const [kind, setKind] = useState('');
  const [status, setStatus] = useState('open');
  const [scanning, setScanning] = useState(false);
  const [lastScan, setLastScan] = useState<{ found: number; new: number; cleared: number; truncated: boolean } | null>(null);
  const [resolving, setResolving] = useState<Conflict | null>(null);
  const watch = useJobs(ws);

  const load = useCallback(async () => {
    const q = new URLSearchParams({ limit: '200' });
    if (kind) q.set('kind', kind);
    if (status) q.set('status', status);
    try { setItems(await api(`${base}/conflicts?${q}`)); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, [base, kind, status]);
  useEffect(() => { load(); }, [load]);

  async function scan() {
    setScanning(true);
    try {
      const r = await post<{ job_id: string }>(`${base}/conflicts/scan`);
      const job = await watch(r.job_id);
      setLastScan(job.result);
      toast(`Scan finished: ${plural(job.result.found, 'conflict')} found, ${job.result.new} new`);
      await load();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setScanning(false); }
  }

  return (
    <Section title="Conflicts" help="Facts that cannot all be true together, for example two birthplaces for one person. You decide which one holds."
      right={<>
        <select aria-label="Filter by kind of conflict" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">all kinds</option>{Object.entries(KIND).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <select aria-label="Filter by status" value={status} onChange={(e) => setStatus(e.target.value)}>
          {Object.entries(CSTATUS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}<option value="">any status</option>
        </select>
        {level >= LEVEL.editor && <button onClick={scan} disabled={scanning}>{scanning ? 'Scanning…' : 'Scan'}</button>}
      </>}>
      {scanning && <div aria-live="polite"><Loading what="Checking all facts against the ontology" /></div>}
      {lastScan && !scanning && <p className="hint">Last scan: {plural(lastScan.found, 'conflict')} found, {lastScan.new} new,{' '}
        {lastScan.cleared} no longer present.{lastScan.truncated ? ' The graph is larger than one scan can read, so this is incomplete.' : ''}</p>}
      {err ? <ErrorBox text={err} onRetry={load} /> : !items ? <Loading what="Loading conflicts" />
        : items.items.length === 0 ? (
          <div className="empty">{status === 'open' ? 'No open conflicts. Use "Scan" to check the graph again.' : 'Nothing here.'}</div>
        ) : items.items.map((c) => (
          <div key={c.id} className="map-table">
            <div className="toolbar" style={{ marginBottom: 4 }}>
              <span className="pill warn">{KIND[c.kind] ?? c.kind}</span>
              <span className={`pill ${c.status === 'open' ? 'running' : c.status === 'resolved' ? 'done' : ''}`}>{CSTATUS[c.status] ?? c.status}</span>
              <div className="spacer" />
              <span className="muted small">last seen {when(c.last_seen_at)}</span>
              {level >= LEVEL.reviewer && c.status === 'open' && (
                <button className="small-btn" aria-label={`Resolve: ${c.summary}`} onClick={() => setResolving(c)}>Resolve</button>)}
            </div>
            <p style={{ margin: '4px 0 8px' }}>{c.summary}</p>
            <div className="grid2" style={{ gap: 10 }}>
              {c.facts.map((f) => (
                <div key={f.label} className="list-row" style={{ border: '1px solid var(--line)' }}>
                  <div><span className="pill">{f.label}</span> <b>{factText(f)}</b></div>
                  <div className="muted small">
                    {f.type === 'edge' && <>{f.source_class} → {f.target_class} · </>}
                    {f.type === 'ontology' ? `${f.severity ?? ''} ${f.code ?? ''}`
                      : f.derived ? 'derived by a rule' : 'approved fact'}
                    {f.confidence != null && ` · confidence ${f.confidence.toFixed(2)}`}
                  </div>
                  {(f.periods ?? []).length > 0 && <div className="small">Valid: {f.periods!.map((p) =>
                    `${p.valid_from?.slice(0, 10) ?? 'always'} to ${p.valid_to?.slice(0, 10) ?? 'now'}`).join('; ')}</div>}
                  {(f.evidence ?? []).filter((e) => e.evidence).slice(0, 3).map((e, i) => (
                    <blockquote key={i} className="small" style={{ margin: '6px 0' }}>{e.evidence}</blockquote>))}
                </div>
              ))}
            </div>
            {c.status !== 'open' && c.status !== 'cleared' && (
              <div style={{ marginTop: 8 }}>
                <p className="small" style={{ margin: '0 0 4px' }}><b>Decision:</b> {choiceText(c, c.resolution).title}
                  {c.resolved_by && <span className="muted"> by {c.resolved_by} {when(c.resolved_at)}</span>}{c.note && <> · &ldquo;{c.note}&rdquo;</>}</p>
                <ActionBox action={c.action ?? {}} />
              </div>)}
          </div>
        ))}
      {items?.truncated && <p className="hint">Only the first 200 are shown. Filter by kind to see others.</p>}
      {resolving && <ResolveDialog ws={ws} conflict={resolving} onClose={() => setResolving(null)}
        onDone={(saved) => setItems((cur) => (cur ? { ...cur, items: cur.items.map((x) => (x.id === saved.id ? saved : x)).filter((x) => !status || x.status === status) } : cur))} />}
    </Section>
  );
}

// ───────────────────────────────────────── ontology packs ─────────────────────────────────────────
type Pack = {
  id: string; name: string; domain: string; publisher: string; license: string; license_note?: string; homepage: string;
  description: string; classes: number; relations: number; axioms: number;
};
type ImportOut = {
  dry_run: boolean; version?: number; sample_classes?: string[]; sample_relations?: string[];
  report: { classes: number; relations: number; resulting_classes: number; resulting_relations: number; warnings: string[] };
};

function PacksTab({ ws, level }: { ws: string; level: number }) {
  const [packs, setPacks] = useState<Pack[] | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState('');
  const [preview, setPreview] = useState<{ pack: Pack; out: ImportOut } | null>(null);
  const canEdit = level >= LEVEL.editor;

  const load = useCallback(async () => {
    try { setPacks(await api<Pack[]>('/reasoning/packs')); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, []);
  useEffect(() => { load(); }, [load]);

  async function run(pack: Pack, dryRun: boolean) {
    setBusy(`${pack.id}:${dryRun ? 'preview' : 'import'}`);
    try {
      const out = await post<ImportOut>(`/workspaces/${ws}/ontology/library/${pack.id}`, { mode: 'merge', dry_run: dryRun });
      if (dryRun) setPreview({ pack, out });
      else { setPreview(null); toast(`${pack.name} added: the ontology is now version ${out.version}`); notifyChanged(); }
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!packs) return <Loading what="Loading ontology packs" />;
  return (
    <Section title="Ontology packs" help="Standard vocabularies that ship with OntologyBuilder, no download needed. Importing one adds its classes, relations and rules to this workspace's ontology as a new version.">
      {packs.length === 0 ? <div className="empty">No built-in packs are installed.</div> : (
        <div className="pack-grid">
          {packs.map((p) => (
            <div key={p.id} className="pack">
              <div className="pack-head"><b>{p.name}</b><span className="tag">{p.domain}</span></div>
              <p className="desc">{p.description}</p>
              <p className="small" style={{ margin: '4px 0' }}>Contains <b>{p.classes}</b> classes, <b>{p.relations}</b> relations and{' '}
                <b>{p.axioms}</b> rules and constraints.</p>
              <p className="muted small" style={{ margin: '4px 0' }}>{p.publisher} · <span title={p.license_note}>{p.license}</span>
                {p.homepage && <> · <a href={p.homepage} target="_blank" rel="noreferrer">about</a></>}</p>
              {canEdit && (
                <div className="row">
                  <button className="secondary small-btn" disabled={!!busy} aria-label={`Preview import of ${p.name}`} onClick={() => run(p, true)}>
                    {busy === `${p.id}:preview` ? 'Checking…' : 'Preview import'}</button>
                </div>)}
              <details className="small"><summary>Import from the command line</summary>
                <CopyBox label={`command to import ${p.name}`} text={`python -m graphbuilder.cli library import ${p.id} --ws ${ws}`} />
              </details>
            </div>
          ))}
        </div>
      )}
      {!canEdit && <p className="muted small">Only editors can import a pack.</p>}
      <p className="hint">When a name already exists in your ontology (several packs define Person or Organization), your version is kept.</p>
      {preview && (
        <Modal title={`Import ${preview.pack.name}`} onClose={() => { if (!busy) setPreview(null); }}>
          <p>This adds <b>{preview.out.report.classes}</b> classes and <b>{preview.out.report.relations}</b> relations. Afterwards the
            ontology has {preview.out.report.resulting_classes} classes and {preview.out.report.resulting_relations} relations.
            Existing names are kept as they are. Nothing has been changed yet.</p>
          {(preview.out.sample_classes ?? []).length > 0 && <p className="small"><b>Classes, for example:</b> {preview.out.sample_classes!.join(', ')}</p>}
          {(preview.out.sample_relations ?? []).length > 0 && <p className="small"><b>Relations, for example:</b> {preview.out.sample_relations!.slice(0, 8).join('; ')}</p>}
          {preview.out.report.warnings.length > 0 && <ul className="small warn">{preview.out.report.warnings.map((w) => <li key={w}>{w}</li>)}</ul>}
          <div className="row">
            <div className="spacer" />
            <button className="ghost" disabled={!!busy} onClick={() => setPreview(null)}>Cancel</button>
            <button disabled={!!busy} onClick={() => run(preview.pack, false)}>{busy ? 'Importing…' : 'Import into this workspace'}</button>
          </div>
        </Modal>
      )}
    </Section>
  );
}

// ───────────────────────────────────────── unknown terms ─────────────────────────────────────────
type Term = { id: string; term: string; kind: 'class' | 'relation'; count: number; examples: string[]; status: string; promoted_version: number | null };

function PromoteDialog({ ws, term, classes, onClose, onDone }: { ws: string; term: Term; classes: string[]; onClose: () => void; onDone: (t: Term) => void }) {
  const [f, setF] = useState({ name: '', parent: '', domain: '', range: '', description: '', view: 'entity' });
  const [busy, setBusy] = useState(false);
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setF({ ...f, [k]: e.target.value });
  const isRel = term.kind === 'relation';

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await post<Term & { name: string; version: number }>(`/workspaces/${ws}/reasoning/unknown-terms/${term.id}/promote`, {
        name: f.name.trim(), description: f.description, view: f.view,
        ...(isRel ? { domain: f.domain, range: f.range } : { parent: f.parent || null }) });
      toast(`Added "${r.name}" to the ontology (version ${r.version})`);
      notifyChanged(); onDone(r); onClose();
    } catch (err) { toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  return (
    <Modal title={`Add "${term.term}" to the ontology`} onClose={() => { if (!busy) onClose(); }}>
      <p className="hint">Creates a new {isRel ? 'relation' : 'class'} and saves the ontology as a new version. Documents read from now on can use it.</p>
      <form onSubmit={submit} className="form-grid">
        <label className="span2">Name <span className="muted small">(leave empty to use the term as it is, tidied up)</span>
          <input value={f.name} onChange={set('name')} maxLength={100} placeholder={isRel ? 'e.g. suppliedBy' : 'e.g. SupplyContract'} /></label>
        {isRel ? (<>
          <label>From (kind of entity)
            <select value={f.domain} onChange={set('domain')} required><option value="">choose…</option>{classes.map((c) => <option key={c}>{c}</option>)}</select></label>
          <label>To (kind of entity)
            <select value={f.range} onChange={set('range')} required><option value="">choose…</option>{classes.map((c) => <option key={c}>{c}</option>)}</select></label>
          <label>Type of relation
            <select value={f.view} onChange={set('view')}>
              <option value="entity">between entities</option><option value="semantic">meaning</option>
              <option value="temporal">time</option><option value="causal">cause and effect</option></select></label>
        </>) : (
          <label className="span2">Is a kind of
            <select value={f.parent} onChange={set('parent')}><option value="">(nothing more general)</option>{classes.map((c) => <option key={c}>{c}</option>)}</select></label>
        )}
        <label className="span2">Description (optional)<input value={f.description} onChange={set('description')} maxLength={500} /></label>
        <div className="row span2">
          <div className="spacer" />
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>Cancel</button>
          <button disabled={busy}>{busy ? 'Adding…' : 'Add to ontology'}</button>
        </div>
      </form>
    </Modal>
  );
}

function TermsTab({ ws, level }: { ws: string; level: number }) {
  const base = `/workspaces/${ws}/reasoning/unknown-terms`;
  const [terms, setTerms] = useState<Term[] | null>(null);
  const [err, setErr] = useState('');
  const [status, setStatus] = useState('seen');
  const [kind, setKind] = useState('');
  const [classes, setClasses] = useState<string[]>([]);
  const [promoting, setPromoting] = useState<Term | null>(null);
  const [busy, setBusy] = useState('');
  const canReview = level >= LEVEL.reviewer;

  const load = useCallback(async () => {
    const q = new URLSearchParams({ limit: '200' });
    if (status) q.set('status', status);
    if (kind) q.set('kind', kind);
    try { setTerms(await api<Term[]>(`${base}?${q}`)); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, [base, status, kind]);
  useEffect(() => { load(); }, [load]);
  const loadClasses = useCallback(() => {
    api(`/workspaces/${ws}/ontology`).then((r) => setClasses(r.ontology.classes.map((c: { name: string }) => c.name).sort())).catch(() => {});
  }, [ws]);
  useEffect(() => { loadClasses(); }, [loadClasses]);

  /** put a changed term into the list, or drop it when it no longer matches the status filter */
  const place = (t: Term) => setTerms((cur) => cur?.map((x) => (x.id === t.id ? t : x)).filter((x) => !status || x.status === status) ?? cur);

  async function ignore(t: Term) {
    setBusy(t.id);
    try { place(await post<Term>(`${base}/${t.id}/ignore`)); toast(`"${t.term}" will no longer be shown`, 'info'); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  return (
    <Section title="Unknown terms" help="Kinds of things and relations the documents keep mentioning but the ontology does not have. Add the useful ones; ignore the rest."
      right={<>
        <select aria-label="Filter by kind of term" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">classes and relations</option><option value="class">classes</option><option value="relation">relations</option>
        </select>
        <select aria-label="Filter by status" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="seen">waiting</option><option value="promoted">added</option><option value="ignored">ignored</option><option value="">any status</option>
        </select>
      </>}>
      {err ? <ErrorBox text={err} onRetry={load} /> : !terms ? <Loading what="Loading unknown terms" />
        : terms.length === 0 ? (
          <div className="empty">{status === 'seen' ? 'No unknown terms. They appear here when a document mentions a kind of thing or relation the ontology does not have.' : 'Nothing here.'}</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="tbl">
              <thead><tr><th>Term</th><th>Kind</th><th>Times seen</th><th>Examples</th><th>Status</th><th></th></tr></thead>
              <tbody>{terms.map((t) => (
                <tr key={t.id}>
                  <td><b>{t.term}</b></td>
                  <td><span className="cls">{t.kind}</span></td>
                  <td>{t.count}</td>
                  <td className="small">{t.examples.length === 0 ? <span className="muted">none</span>
                    : t.examples.slice(0, 3).map((ex, i) => <div key={i}>&ldquo;{ex}&rdquo;</div>)}</td>
                  <td>{t.status === 'promoted' ? <span className="pill done">added{t.promoted_version ? ` in v${t.promoted_version}` : ''}</span>
                    : t.status === 'ignored' ? <span className="pill">ignored</span> : <span className="pill running">waiting</span>}</td>
                  <td className="row-actions">
                    {canReview && t.status !== 'promoted' && (
                      <button className="small-btn" disabled={!!busy} aria-label={`Promote ${t.term}`} onClick={() => setPromoting(t)}>Promote</button>)}
                    {canReview && t.status === 'seen' && (
                      <button className="ghost small-btn" disabled={!!busy} aria-label={`Ignore ${t.term}`} onClick={() => ignore(t)}>
                        {busy === t.id ? 'Working…' : 'Ignore'}</button>)}
                  </td>
                </tr>))}
              </tbody>
            </table>
          </div>
        )}
      {promoting && <PromoteDialog ws={ws} term={promoting} classes={classes} onClose={() => setPromoting(null)}
        onDone={(t) => { place(t); settle().then(loadClasses); }} />}
    </Section>
  );
}

// ───────────────────────────────────────── page ─────────────────────────────────────────
const TABS = [['rules', 'Rules'], ['conflicts', 'Conflicts'], ['packs', 'Ontology packs'], ['terms', 'Unknown terms']] as const;
type TabId = typeof TABS[number][0];

export default function ReasoningPage() {
  const { ws } = useParams<{ ws: string }>();
  const [tab, setTab] = useState<TabId>('rules');
  const [level, setLevel] = useState(0);

  useEffect(() => {
    getMe().then((m) => setLevel(Math.max(0, ...m.roles.map((r) => LEVEL[r] ?? 0)))).catch(() => setLevel(0));
    const fromHash = window.location.hash.slice(1);
    if (TABS.some(([id]) => id === fromHash)) setTab(fromHash as TabId);
  }, []);
  const go = (id: TabId) => { setTab(id); window.history.replaceState(null, '', `#${id}`); };

  return (
    <div>
      <p className="page-intro muted">Rules and conflicts: let the graph work out what follows from the approved facts, and find facts
        that contradict each other or the ontology.</p>
      <div className="seg" role="tablist" aria-label="Rules and conflicts sections" style={{ maxWidth: 640 }}>
        {TABS.map(([id, label]) => (
          <button key={id} type="button" role="tab" aria-selected={tab === id} className={tab === id ? 'on' : ''} onClick={() => go(id)}>{label}</button>
        ))}
      </div>
      {tab === 'rules' && <RulesTab ws={ws} level={level} />}
      {tab === 'conflicts' && <ConflictsTab ws={ws} level={level} />}
      {tab === 'packs' && <PacksTab ws={ws} level={level} />}
      {tab === 'terms' && <TermsTab ws={ws} level={level} />}
    </div>
  );
}
