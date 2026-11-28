'use client';

// Ask your databases: questions answered from a mapped database through a reviewed list of business terms and
// measures. Contract: docs/features/text2sql.md

import Link from 'next/link';
import { useParams } from 'next/navigation';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { CopyBox, ErrorBox, Loading, Modal, Section, useConfirm } from '@/app/admin/ui';
import { toast } from '@/components/Toast';
import { api, getMe, post, put } from '@/lib/api';
import { errMsg } from '@/lib/util';

const LEVEL: Record<string, number> = { viewer: 0, reviewer: 1, editor: 2, admin: 3 };
const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString() : '');
const csv = (s: string) => s.split(',').map((x) => x.trim()).filter(Boolean);

/**
 * DELETE that expects "204 No Content". The shared api() helper tries to parse the empty body as JSON (the backend
 * labels the empty answer application/json), so this page sends deletes itself, with the same sign-in as api().
 */
async function del(path: string): Promise<void> {
  let t: string | null = null;
  try { t = window.localStorage.getItem('gb_token'); } catch { /* storage unavailable */ }
  const r = await fetch(`/api${path}`, { method: 'DELETE', credentials: 'same-origin', cache: 'no-store',
    headers: t ? { Authorization: `Bearer ${t}` } : undefined });
  if (r.ok) return;
  const text = await r.text();
  let detail: unknown = text;
  try { detail = JSON.parse(text)?.detail ?? text; } catch { /* plain text */ }
  throw new Error(typeof detail === 'string' && detail ? detail : `Could not delete (error ${r.status})`);
}

/**
 * The backend saves a change just after it has answered, so a list fetched in the same instant can still be the
 * old one. Screens here update from the answer itself where they can, and otherwise wait this moment before refetching.
 */
const settle = () => new Promise<void>((ok) => setTimeout(ok, 250));

type Project = { id: string; name: string; origin: string; connection: string; tables: number; included: number };
type Term = {
  id: string; key: string; kind: 'entity' | 'attribute'; name: string; synonyms: string[]; description: string;
  table: string; column: string; datatype: string; source: string;
};
type Measure = {
  id: string; key: string; name: string; synonyms: string[]; description: string; expression: string; table: string;
  grain: string; filters: string[]; status: 'draft' | 'certified'; certified_by: string; certified_at: string | null; source: string;
};
type Layer = {
  dialect: string; tables: { table: string; key: string; class_name: string; columns: Record<string, string> }[];
  terms: Term[]; measures: Measure[];
  joins: { id: string; from_table: string; to_table: string; relation: string }[];
};
type PlanFilter = { term: string; op: string; value?: unknown };
type Plan = {
  entities?: string[]; columns?: string[]; measures?: string[]; aggregates?: { func: string; term: string }[];
  filters?: PlanFilter[]; group_by?: string[]; order_by?: { ref: string; direction?: string }[]; limit?: number | null;
  distinct?: boolean; join_hints?: string[];
  time_range?: { term: string; start?: string | null; end?: string | null; grain?: string | null } | null;
  [k: string]: unknown;
};
type Correction = { term: string; given: string; used?: string; suggestions?: string[]; applied: boolean };
type Answer = {
  answerable: 'yes' | 'partial' | 'no'; reason: string; clarification: string | null; missing: string[]; plan: Plan | null;
  sql: string; columns: string[]; rows: unknown[][]; row_count: number; truncated: boolean; warnings: string[];
  corrections: Correction[]; join_options: string[][]; uses_draft_measures: boolean; executed: boolean; error: string;
  run_id: string; steps: { step: string; ok: boolean; detail: string; ms: number }[];
};
type Run = {
  id: string; question: string; answerable: string; reason: string; executed: boolean; row_count: number; ms: number;
  feedback: string; actor: string; created_at: string; origin: string;
};
type Bootstrap = {
  terms_created: number; terms_total: number; measures_drafted: number; stale_terms: string[];
  llm: null | { error: string; synonyms_added: number; measures_drafted: number; rejected: { name: string; reason: string }[] };
};

const VERDICT: Record<string, { text: string; pill: string }> = {
  yes: { text: 'Answered', pill: 'done' }, partial: { text: 'Partly answered', pill: 'warn' }, no: { text: 'Not covered', pill: 'failed' },
};
const FUNC: Record<string, string> = { count: 'number of', count_distinct: 'number of different', sum: 'total of', avg: 'average of',
  min: 'smallest', max: 'largest' };
const STEP: Record<string, string> = { retrieve: 'Looked up matching business terms', plan: 'Worked out what is being asked',
  repair: 'Corrected the plan after a database error', verify: 'Checked the plan against the terms and the data',
  compile: 'Wrote the query and checked it is read-only', execute: 'Ran the query' };

function cell(v: unknown): string {
  if (v === null || v === undefined) return '';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : v.toLocaleString('en-US', { maximumFractionDigits: 4 });
  return typeof v === 'object' ? JSON.stringify(v) : String(v);
}

/** The plan as a short list of plain sentences, using the business names of the terms. */
function planWords(plan: Plan, label: (key: string) => string): string[] {
  const out: string[] = [];
  const list = (xs: string[]) => xs.map(label).join(', ');
  if (plan.entities?.length) out.push(`About: ${list(plan.entities)}`);
  if (plan.columns?.length) out.push(`Show: ${list(plan.columns)}`);
  if (plan.measures?.length) out.push(`Calculate: ${list(plan.measures)}`);
  if (plan.aggregates?.length) out.push(`Calculate: ${plan.aggregates.map((a) => `${FUNC[a.func] ?? a.func} ${label(a.term)}`).join(', ')}`);
  for (const f of plan.filters ?? []) {
    const v = Array.isArray(f.value) ? f.value.map(cell).join(', ') : cell(f.value);
    out.push(`Only where ${label(f.term)} ${f.op}${v ? ` ${v}` : ''}`);
  }
  if (plan.time_range) {
    const t = plan.time_range;
    out.push(`Period: ${label(t.term)} from ${t.start ?? 'the beginning'} up to ${t.end ?? 'now'}${t.grain ? `, per ${t.grain}` : ''}`);
  }
  if (plan.group_by?.length) out.push(`For each: ${list(plan.group_by)}`);
  if (plan.order_by?.length) out.push(`Sorted by: ${plan.order_by.map((o) => `${label(o.ref)}${o.direction === 'desc' ? ' (highest first)' : ''}`).join(', ')}`);
  if (plan.limit) out.push(`At most ${plan.limit} rows`);
  if (plan.distinct) out.push('Without repeated rows');
  if (plan.join_hints?.length) out.push(`Connected through: ${plan.join_hints.join(', ')}`);
  return out;
}

// ───────────────────────────────────────── ask ─────────────────────────────────────────
function AnswerCard({ answer, label, busy, onPickValue, onPickJoin, onFeedback, feedback }: {
  answer: Answer; label: (k: string) => string; busy: boolean; feedback: string;
  onPickValue: (c: Correction, value: string) => void; onPickJoin: (path: string[]) => void; onFeedback: (rating: 'up' | 'down') => void;
}) {
  const v = VERDICT[answer.answerable] ?? VERDICT.no;
  const modelDown = !answer.plan && answer.steps.some((s) => s.step === 'plan' && !s.ok);
  const open = answer.corrections.filter((c) => !c.applied && (c.suggestions ?? []).length > 0);
  const words = answer.plan ? planWords(answer.plan, label) : [];
  return (
    <section className="card" aria-live="polite">
      <div className="toolbar">
        <span className={`pill ${v.pill}`} style={{ fontSize: 14 }}>{v.text}</span>
        {answer.executed && <span className="muted small">{answer.row_count} row{answer.row_count === 1 ? '' : 's'}</span>}
        <div className="spacer" />
        {answer.run_id && <>
          <span className="muted small">Was this right?</span>
          <button className="ghost small-btn" aria-label="Good answer" aria-pressed={feedback === 'up'} disabled={busy}
            style={feedback === 'up' ? { borderColor: 'var(--ok)', color: 'var(--ok)' } : undefined} onClick={() => onFeedback('up')}>👍</button>
          <button className="ghost small-btn" aria-label="Wrong answer" aria-pressed={feedback === 'down'} disabled={busy}
            style={feedback === 'down' ? { borderColor: 'var(--danger)', color: 'var(--danger)' } : undefined} onClick={() => onFeedback('down')}>👎</button>
        </>}
      </div>

      {modelDown ? <p>The AI model that reads questions is not available, so this question could not be understood. Ask an administrator
        to check the AI model settings.</p>
        : answer.reason && <p style={{ margin: '4px 0' }}>{answer.answerable === 'yes' ? answer.reason : <><b>Why:</b> {answer.reason}</>}</p>}
      {answer.missing.length > 0 && <p className="small">Not in the business terms yet: {answer.missing.map((m) => <span key={m} className="chip-sm">{m}</span>)}</p>}
      {answer.error && <div className="error small">The database refused the query: {answer.error}</div>}

      {answer.clarification && (
        <div className="banner warn-banner" style={{ display: 'block' }}>
          <b>One question back to you</b>
          <p style={{ margin: '4px 0' }}>{answer.clarification}</p>
          {open.map((c) => (
            <div key={`${c.term}:${c.given}`} className="chips">
              <span className="small" style={{ alignSelf: 'center' }}>Instead of &ldquo;{c.given}&rdquo; for {label(c.term)}:</span>
              {c.suggestions!.map((s) => (
                <button key={s} type="button" className="chip" disabled={busy} onClick={() => onPickValue(c, s)}>{s}</button>))}
            </div>))}
          {answer.join_options.length > 0 && (
            <div className="chips">
              {answer.join_options.map((path) => (
                <button key={path.join('|')} type="button" className="chip" disabled={busy} onClick={() => onPickJoin(path)}>through {path.join(', then ')}</button>))}
            </div>)}
          {open.length === 0 && answer.join_options.length === 0 && <p className="hint" style={{ margin: 0 }}>Add the detail to your question and ask again.</p>}
        </div>
      )}

      {(answer.warnings.length > 0 || answer.uses_draft_measures) && (
        <ul className="small warn" style={{ paddingLeft: 18 }}>
          {answer.uses_draft_measures && !answer.warnings.some((w) => /draft|certif/i.test(w))
            && <li>This answer uses a measure that has not been certified yet. Treat the numbers as provisional.</li>}
          {answer.warnings.map((w) => <li key={w}>{w}</li>)}
        </ul>)}
      {answer.corrections.filter((c) => c.applied).map((c) => (
        <p key={`${c.term}:${c.given}`} className="hint">Read &ldquo;{c.given}&rdquo; as &ldquo;{c.used}&rdquo; for {label(c.term)}.</p>))}

      {answer.executed && (answer.rows.length === 0 ? <div className="empty" style={{ padding: 20 }}>The query ran and found no rows.</div> : (
        <div style={{ overflowX: 'auto', maxHeight: 420 }}>
          <table className="tbl" aria-label="Result">
            <thead><tr>{answer.columns.map((c) => <th key={c}>{label(c)}</th>)}</tr></thead>
            <tbody>{answer.rows.map((r, i) => <tr key={i}>{r.map((x, j) => <td key={j}>{cell(x)}</td>)}</tr>)}</tbody>
          </table>
        </div>))}
      {answer.truncated && <p className="hint">Showing the first {answer.rows.length} rows. There are more: narrow the question to see the rest.</p>}
      {!answer.executed && answer.sql && !answer.error && <p className="hint">The query was prepared but not run.</p>}

      {(words.length > 0 || answer.sql || answer.steps.length > 0) && (
        <details style={{ marginTop: 10 }}>
          <summary>How this was answered</summary>
          {words.length > 0 && <><h4>What was understood</h4><ul className="small">{words.map((w) => <li key={w}>{w}</li>)}</ul></>}
          {answer.steps.length > 0 && <>
            <h4>Steps</h4>
            <ol className="small">{answer.steps.map((s, i) => (
              <li key={i}>{s.ok ? '✓' : '✗'} {STEP[s.step] ?? s.step} <span className="muted">({s.detail}{s.ms ? `, ${s.ms} ms` : ''})</span></li>))}</ol>
          </>}
          {answer.sql && <><h4>The query that ran (SQL)</h4><CopyBox pre label="SQL query" text={answer.sql} /></>}
        </details>)}
    </section>
  );
}

function AskTab({ ws, project, layer }: { ws: string; project: Project; layer: Layer | null }) {
  const base = `/workspaces/${ws}/text2sql`;
  const [question, setQuestion] = useState('');
  const [asked, setAsked] = useState('');
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [feedback, setFeedback] = useState('');
  const [busy, setBusy] = useState('');
  const [runs, setRuns] = useState<Run[] | null>(null);
  const [runsErr, setRunsErr] = useState('');

  const names = useMemo(() => {
    const m = new Map<string, string>();
    layer?.terms.forEach((t) => m.set(t.key, t.name));
    layer?.measures.forEach((x) => m.set(x.key, x.name));
    return m;
  }, [layer]);
  const label = useCallback((k: string) => names.get(k) ?? k, [names]);

  const loadRuns = useCallback(async () => {
    try { setRuns(await api<Run[]>(`${base}/runs?project_id=${project.id}&limit=20`)); setRunsErr(''); }
    catch (e) { setRunsErr(errMsg(e)); }
  }, [base, project.id]);
  useEffect(() => { setAnswer(null); setAsked(''); setRuns(null); loadRuns(); }, [loadRuns]);

  async function send(path: 'ask' | 'plan', body: Record<string, unknown>, q: string) {
    setBusy('ask');
    try {
      const a = await post<Answer>(`${base}/${path}`, { project_id: project.id, question: q, ...body });
      setAnswer(a); setAsked(q); setFeedback('');
      settle().then(loadRuns);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }
  const ask = (q: string) => { if (q.trim()) send('ask', {}, q.trim()); };

  // a clicked suggestion re-runs the same plan with that one detail filled in (no second guess by the model)
  function pickValue(c: Correction, value: string) {
    if (!answer?.plan) { ask(`${asked} (${c.term} = ${value})`); return; }
    const plan: Plan = structuredClone(answer.plan);
    for (const f of plan.filters ?? []) {
      if (f.term !== c.term) continue;
      if (Array.isArray(f.value)) f.value = f.value.map((x) => (String(x) === c.given ? value : x));
      else if (String(f.value) === c.given) f.value = value;
    }
    send('plan', { plan }, asked);
  }
  function pickJoin(path: string[]) {
    if (!answer?.plan) { ask(`${asked} (through ${path.join(', ')})`); return; }
    send('plan', { plan: { ...answer.plan, join_hints: path } }, asked);
  }

  async function rate(rating: 'up' | 'down') {
    if (!answer?.run_id) return;
    const next = feedback === rating ? '' : rating;        // clicking the same thumb again takes it back
    setBusy('feedback');
    try {
      const r = await post<{ example: boolean }>(`${base}/runs/${answer.run_id}/feedback`, { rating: next });
      setFeedback(next);
      toast(next === '' ? 'Feedback removed' : r.example ? 'Thanks. This answer is now an example for similar questions.' : 'Thanks for the feedback');
      setRuns((rs) => rs?.map((x) => (x.id === answer.run_id ? { ...x, feedback: next } : x)) ?? rs);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  const measures = layer?.measures ?? [];
  return (
    <div className="grid2 wide-left">
      <div>
        <Section title="Ask your databases" help="Ask in your own words. The answer is built only from the reviewed business terms and measures. If they do not cover the question, you are told so instead of getting a guess.">
          <form onSubmit={(e) => { e.preventDefault(); ask(question); }}>
            <textarea aria-label="Your question" rows={2} maxLength={2000} value={question} onChange={(e) => setQuestion(e.target.value)}
              placeholder="e.g. total loan principal by customer segment"
              onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(question); } }} />
            <div className="row">
              <button disabled={!!busy || !question.trim()}>{busy === 'ask' ? 'Working on it…' : 'Ask'}</button>
              <span className="hint">Database: <b>{project.name}</b>. Queries are read-only.</span>
            </div>
          </form>
          {layer && layer.terms.length === 0 && <p className="warn small">This database has no business terms yet. Create them on the
            &ldquo;Business terms and measures&rdquo; tab first.</p>}
          {measures.length > 0 && !answer && (
            <div className="chips" aria-label="Things you can ask about">
              <span className="small muted" style={{ alignSelf: 'center' }}>You can ask about:</span>
              {measures.slice(0, 8).map((m) => (
                <button key={m.id} type="button" className="chip idle" disabled={!!busy} onClick={() => { setQuestion(m.name); ask(m.name); }}>{m.name}</button>))}
            </div>)}
        </Section>
        {busy === 'ask' && <Loading what="Reading the question, checking it and running the query" />}
        {answer && busy !== 'ask' && <>
          <p className="muted small" style={{ margin: '0 0 6px' }}>You asked: &ldquo;{asked}&rdquo;</p>
          <AnswerCard answer={answer} label={label} busy={!!busy} feedback={feedback} onPickValue={pickValue} onPickJoin={pickJoin} onFeedback={rate} />
        </>}
      </div>

      <Section title="Recent questions" help="The last questions asked of this database. Click one to ask it again.">
        {runsErr ? <ErrorBox text={runsErr} onRetry={loadRuns} /> : !runs ? <Loading what="Loading recent questions" />
          : runs.filter((r) => r.question).length === 0 ? <p className="muted small">No questions yet.</p>
            : runs.filter((r) => r.question).map((r) => {
              const v = VERDICT[r.answerable] ?? VERDICT.no;
              return (
                <button key={r.id} type="button" className="list-row ghost" disabled={!!busy}
                  style={{ display: 'block', width: '100%', textAlign: 'left', color: 'var(--ink)' }}
                  onClick={() => { setQuestion(r.question); ask(r.question); }}>
                  <div>{r.question}</div>
                  <div className="muted small"><span className={`pill ${v.pill}`}>{v.text}</span>{' '}
                    {r.executed ? `${r.row_count} row${r.row_count === 1 ? '' : 's'} · ` : ''}{r.actor} · {when(r.created_at)}
                    {r.feedback === 'up' ? ' · 👍' : r.feedback === 'down' ? ' · 👎' : ''}</div>
                </button>
              );
            })}
      </Section>
    </div>
  );
}

// ───────────────────────────────────────── terms and measures ─────────────────────────────────────────
function TermDialog({ ws, project, layer, term, onClose, onSaved }: { ws: string; project: Project; layer: Layer; term: Term | null;
  onClose: () => void; onSaved: (t: Term) => void }) {
  const [f, setF] = useState({ kind: term?.kind ?? 'attribute', table: term?.table ?? layer.tables[0]?.table ?? '', column: term?.column ?? '',
    name: term?.name ?? '', synonyms: (term?.synonyms ?? []).join(', '), description: term?.description ?? '' });
  const [busy, setBusy] = useState(false);
  const cols = Object.keys(layer.tables.find((t) => t.table === f.table)?.columns ?? {});

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const saved = term
        ? await put<Term>(`/workspaces/${ws}/text2sql/terms/${term.id}`, { name: f.name.trim(), synonyms: csv(f.synonyms), description: f.description })
        : await post<Term>(`/workspaces/${ws}/text2sql/terms`, { project_id: project.id, kind: f.kind, table: f.table,
          column: f.kind === 'attribute' ? f.column : '', name: f.name.trim(), synonyms: csv(f.synonyms), description: f.description });
      toast(term ? 'Term saved' : 'Term added'); onSaved(saved); onClose();
    } catch (err) { toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  return (
    <Modal title={term ? `Edit term: ${term.name}` : 'Add a business term'} onClose={() => { if (!busy) onClose(); }}>
      <p className="hint">A term is the everyday name of a table or column, plus other words people use for it.</p>
      <form onSubmit={submit} className="form-grid">
        {term ? <p className="span2 small muted" style={{ margin: 0 }}>Stands for <code>{term.key}</code></p> : (<>
          <label>What it names
            <select aria-label="What it names" value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value as Term['kind'] })}>
              <option value="attribute">a column (a detail, such as status)</option><option value="entity">a table (a thing, such as customer)</option></select></label>
          <label>Table
            <select aria-label="Table" value={f.table} onChange={(e) => setF({ ...f, table: e.target.value, column: '' })} required>
              {layer.tables.map((t) => <option key={t.table} value={t.table}>{t.table}</option>)}</select></label>
          {f.kind === 'attribute' && (
            <label className="span2">Column
              <select aria-label="Column" value={f.column} onChange={(e) => setF({ ...f, column: e.target.value })} required>
                <option value="">choose…</option>{cols.map((c) => <option key={c}>{c}</option>)}</select></label>)}
        </>)}
        <label className="span2">Business name<input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} required maxLength={200} /></label>
        <label className="span2">Other words for it <span className="muted small">(separate with commas)</span>
          <input value={f.synonyms} onChange={(e) => setF({ ...f, synonyms: e.target.value })} placeholder="client, account holder" /></label>
        <label className="span2">Description (optional)<input value={f.description} onChange={(e) => setF({ ...f, description: e.target.value })} /></label>
        <div className="row span2"><div className="spacer" />
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>Cancel</button>
          <button disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
      </form>
    </Modal>
  );
}

function MeasureDialog({ ws, project, layer, measure, onClose, onSaved }: { ws: string; project: Project; layer: Layer; measure: Measure | null;
  onClose: () => void; onSaved: (m: Measure) => void }) {
  const [f, setF] = useState({ name: measure?.name ?? '', expression: measure?.expression ?? '', table: measure?.table ?? '',
    filters: (measure?.filters ?? []).join('\n'), grain: measure?.grain ?? '', description: measure?.description ?? '',
    synonyms: (measure?.synonyms ?? []).join(', ') });
  const [busy, setBusy] = useState(false);
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => setF({ ...f, [k]: e.target.value });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    const body = { name: f.name.trim(), expression: f.expression.trim(), table: f.table, grain: f.grain, description: f.description,
      filters: f.filters.split('\n').map((x) => x.trim()).filter(Boolean), synonyms: csv(f.synonyms) };
    try {
      const m = measure ? await put<Measure>(`/workspaces/${ws}/text2sql/measures/${measure.id}`, body)
        : await post<Measure>(`/workspaces/${ws}/text2sql/measures`, { project_id: project.id, ...body });
      toast(measure?.status === 'certified' && m.status === 'draft' ? 'Saved. The formula changed, so the measure is a draft again.'
        : measure ? 'Measure saved' : 'Measure added as a draft');
      onSaved(m); onClose();
    } catch (err) { toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  return (
    <Modal title={measure ? `Edit measure: ${measure.name}` : 'Add a measure'} onClose={() => { if (!busy) onClose(); }}>
      <p className="hint">A measure is a named calculation, such as &ldquo;total principal&rdquo;. New measures start as drafts until a reviewer certifies them.</p>
      {measure?.status === 'certified' && <p className="warn small">This measure is certified. Changing the formula, conditions or table makes it a draft again.</p>}
      <form onSubmit={submit} className="form-grid">
        <label className="span2">Name<input value={f.name} onChange={set('name')} required maxLength={200} placeholder="Total principal" /></label>
        <label className="span2">Formula <span className="muted small">(one total, count or average over table.column, e.g. SUM(loans.principal))</span>
          <input className="mono" value={f.expression} onChange={set('expression')} required maxLength={4000} placeholder="SUM(loans.principal)" /></label>
        <label>Table <span className="muted small">(needed for COUNT(*))</span>
          <select value={f.table} onChange={set('table')}><option value="">work it out from the formula</option>
            {layer.tables.map((t) => <option key={t.table} value={t.table}>{t.table}</option>)}</select></label>
        <label>Counted per <span className="muted small">(optional)</span><input value={f.grain} onChange={set('grain')} placeholder="loan" /></label>
        <label className="span2">Conditions <span className="muted small">(optional, one per line, e.g. loans.status = &apos;active&apos;)</span>
          <textarea className="mono" rows={2} value={f.filters} onChange={set('filters')} /></label>
        <label className="span2">Other words for it <span className="muted small">(separate with commas)</span>
          <input value={f.synonyms} onChange={set('synonyms')} placeholder="loan book, outstanding principal" /></label>
        <label className="span2">Description (optional)<input value={f.description} onChange={set('description')} /></label>
        <div className="row span2"><div className="spacer" />
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>Cancel</button>
          <button disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
      </form>
    </Modal>
  );
}

function LayerTab({ ws, project, layer, err, reload, change, level }: { ws: string; project: Project; layer: Layer | null; err: string;
  reload: () => Promise<void>; change: (fn: (l: Layer) => Layer) => void; level: number }) {
  const base = `/workspaces/${ws}/text2sql`;
  const [busy, setBusy] = useState('');
  const [useAi, setUseAi] = useState(false);
  const [boot, setBoot] = useState<Bootstrap | null>(null);
  const [filter, setFilter] = useState('');
  const [termDlg, setTermDlg] = useState<{ term: Term | null } | null>(null);
  const [measureDlg, setMeasureDlg] = useState<{ measure: Measure | null } | null>(null);
  const { ask, dialog } = useConfirm();
  const canEdit = level >= LEVEL.editor;
  const canReview = level >= LEVEL.reviewer;

  const byName = (a: { name: string }, b: { name: string }) => a.name.localeCompare(b.name);
  const putMeasure = (m: Measure) => change((l) => ({ ...l, measures: [...l.measures.filter((x) => x.id !== m.id), m].sort(byName) }));
  const putTerm = (t: Term) => change((l) => ({ ...l, terms: [...l.terms.filter((x) => x.id !== t.id), t].sort(byName) }));

  async function bootstrap() {
    setBusy('boot');
    try {
      const r = await post<Bootstrap>(`${base}/bootstrap`, { project_id: project.id, llm: useAi });
      setBoot(r);
      toast(`${r.terms_created} new terms, ${r.measures_drafted + (r.llm?.measures_drafted ?? 0)} draft measures`);
      await settle(); await reload();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function certify(m: Measure, certified: boolean) {
    setBusy(m.id);
    try {
      putMeasure(await post<Measure>(`${base}/measures/${m.id}/certify`, { certified }));
      toast(certified ? `"${m.name}" is certified` : `"${m.name}" is a draft again`);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function remove(kind: 'terms' | 'measures', id: string, name: string) {
    try {
      await del(`${base}/${kind}/${id}`); toast(`Deleted "${name}"`, 'info');
      change((l) => ({ ...l, [kind]: (l[kind] as { id: string }[]).filter((x) => x.id !== id) }));
    }
    catch (e) { toast(errMsg(e), 'err'); }
  }

  if (err) return <ErrorBox text={err} onRetry={reload} />;
  if (!layer) return <Loading what="Loading business terms" />;
  const needle = filter.trim().toLowerCase();
  const terms = layer.terms.filter((t) => !needle || `${t.name} ${t.key} ${t.synonyms.join(' ')}`.toLowerCase().includes(needle));

  return (
    <div>
      <Section title="Set up from the mapping" help="Creates a term for every mapped table and column, and a draft &ldquo;how many&rdquo; measure per table. Safe to repeat: terms you edited are kept.">
        {canEdit ? (
          <div className="row wrap">
            <button onClick={bootstrap} disabled={!!busy}>{busy === 'boot' ? 'Creating…' : layer.terms.length ? 'Add missing terms' : 'Create terms and measures'}</button>
            <label><input type="checkbox" checked={useAi} disabled={!!busy} onChange={(e) => setUseAi(e.target.checked)} />{' '}
              Also let the AI suggest other words and measures (saved as drafts)</label>
          </div>
        ) : <p className="muted small">Only editors can create or change terms and measures.</p>}
        {boot && (
          <div className="small" aria-live="polite">
            <p className="ok">{boot.terms_created} terms created ({boot.terms_total} in total), {boot.measures_drafted} draft measures.</p>
            {boot.llm && (boot.llm.error ? <p className="warn">The AI suggestions failed: {boot.llm.error}</p>
              : <p>AI suggestions: {boot.llm.synonyms_added} other words, {boot.llm.measures_drafted} draft measures
                {boot.llm.rejected.length > 0 && `, ${boot.llm.rejected.length} rejected (${boot.llm.rejected.map((r) => `${r.name}: ${r.reason}`).join('; ')})`}.</p>)}
            {boot.stale_terms.length > 0 && <p className="warn">These terms point at tables or columns that left the mapping; delete them:{' '}
              {boot.stale_terms.join(', ')}</p>}
          </div>)}
      </Section>

      <Section title={`Measures (${layer.measures.length})`} help="Named calculations people can ask for. Only certified measures give answers without a warning."
        right={canEdit && <button className="secondary" disabled={!!busy} onClick={() => setMeasureDlg({ measure: null })}>Add measure</button>}>
        {layer.measures.length === 0 ? <div className="empty">No measures yet.{canEdit ? ' Use the button above to create draft measures, or add one.' : ''}</div> : (
          <div style={{ overflowX: 'auto' }}>
            <table className="tbl">
              <thead><tr><th>Name</th><th>Formula</th><th>Other words</th><th>Status</th><th></th></tr></thead>
              <tbody>{layer.measures.map((m) => (
                <tr key={m.id}>
                  <td><b>{m.name}</b>{m.source === 'llm' && <span className="tag">AI suggestion</span>}
                    {m.description && <div className="muted small">{m.description}</div>}</td>
                  <td className="small"><code>{m.expression}</code>
                    {m.filters.length > 0 && <div className="muted">only where {m.filters.join(' and ')}</div>}</td>
                  <td className="small">{m.synonyms.join(', ') || <span className="muted">none</span>}</td>
                  <td>{m.status === 'certified'
                    ? <span className="pill done" title={`by ${m.certified_by} ${when(m.certified_at)}`}>certified</span>
                    : <span className="pill warn">draft</span>}</td>
                  <td className="row-actions">
                    {canReview && (m.status === 'draft'
                      ? <button className="small-btn" disabled={!!busy} aria-label={`Certify ${m.name}`} onClick={() => certify(m, true)}>{busy === m.id ? 'Working…' : 'Certify'}</button>
                      : <button className="ghost small-btn" disabled={!!busy} aria-label={`Withdraw certificate of ${m.name}`} onClick={() => certify(m, false)}>
                        {busy === m.id ? 'Working…' : 'Withdraw'}</button>)}
                    {canEdit && <>
                      <button className="ghost small-btn" disabled={!!busy} aria-label={`Edit measure ${m.name}`} onClick={() => setMeasureDlg({ measure: m })}>Edit</button>
                      <button className="ghost small-btn" disabled={!!busy} aria-label={`Delete measure ${m.name}`}
                        onClick={() => ask(<>Delete the measure <b>{m.name}</b>? Questions that used it will no longer be answered.</>,
                          () => remove('measures', m.id, m.name), { yes: 'Delete', danger: true })}>Delete</button>
                    </>}
                  </td>
                </tr>))}
              </tbody>
            </table>
          </div>)}
      </Section>

      <Section title={`Business terms (${layer.terms.length})`} help="The everyday names of tables and columns. Add the other words your colleagues use so their questions are understood."
        right={<>
          <input aria-label="Search terms" placeholder="search terms" value={filter} onChange={(e) => setFilter(e.target.value)} />
          {canEdit && <button className="secondary" disabled={!!busy || layer.tables.length === 0} onClick={() => setTermDlg({ term: null })}>Add term</button>}
        </>}>
        {layer.terms.length === 0 ? <div className="empty">No terms yet.{canEdit ? ' Use "Create terms and measures" above.' : ''}</div>
          : terms.length === 0 ? <div className="empty">No term matches &ldquo;{filter}&rdquo;.</div> : (
            <div style={{ overflowX: 'auto', maxHeight: 520 }}>
              <table className="tbl">
                <thead><tr><th>Business name</th><th>Stands for</th><th>Other words</th><th>Description</th><th></th></tr></thead>
                <tbody>{terms.map((t) => (
                  <tr key={t.id}>
                    <td><b>{t.name}</b></td>
                    <td className="small"><code>{t.key}</code> <span className="cls">{t.kind === 'entity' ? 'table' : t.datatype || 'column'}</span></td>
                    <td className="small">{t.synonyms.join(', ') || <span className="muted">none</span>}</td>
                    <td className="small muted">{t.description}</td>
                    <td className="row-actions">
                      {canEdit && <>
                        <button className="ghost small-btn" disabled={!!busy} aria-label={`Edit term ${t.name}`} onClick={() => setTermDlg({ term: t })}>Edit</button>
                        <button className="ghost small-btn" disabled={!!busy} aria-label={`Delete term ${t.name}`}
                          onClick={() => ask(<>Delete the term <b>{t.name}</b>? Questions can then no longer use <code>{t.key}</code>.</>,
                            () => remove('terms', t.id, t.name), { yes: 'Delete', danger: true })}>Delete</button>
                      </>}
                    </td>
                  </tr>))}
                </tbody>
              </table>
            </div>)}
        {layer.joins.length > 0 && (
          <details className="small" style={{ marginTop: 8 }}><summary>How the tables are connected ({layer.joins.length})</summary>
            <ul>{layer.joins.map((j) => <li key={j.id}>{j.from_table} → {j.to_table}{j.relation ? ` (${j.relation})` : ''}</li>)}</ul>
          </details>)}
      </Section>

      {termDlg && <TermDialog ws={ws} project={project} layer={layer} term={termDlg.term} onClose={() => setTermDlg(null)} onSaved={putTerm} />}
      {measureDlg && <MeasureDialog ws={ws} project={project} layer={layer} measure={measureDlg.measure} onClose={() => setMeasureDlg(null)} onSaved={putMeasure} />}
      {dialog}
    </div>
  );
}

// ───────────────────────────────────────── page ─────────────────────────────────────────
export default function AskDataPage() {
  const { ws } = useParams<{ ws: string }>();
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [err, setErr] = useState('');
  const [pid, setPid] = useState('');
  const [tab, setTab] = useState<'ask' | 'layer'>('ask');
  const [level, setLevel] = useState(0);
  const [layer, setLayer] = useState<Layer | null>(null);
  const [layerErr, setLayerErr] = useState('');

  const loadProjects = useCallback(async () => {
    try {
      const list = await api<Project[]>(`/workspaces/${ws}/structured`);
      setProjects(list); setErr('');
      setPid((cur) => (list.some((p) => p.id === cur) ? cur : list.find((p) => p.connection)?.id ?? list[0]?.id ?? ''));
    } catch (e) { setErr(errMsg(e)); }
  }, [ws]);
  useEffect(() => {
    loadProjects();
    getMe().then((m) => setLevel(Math.max(0, ...m.roles.map((r) => LEVEL[r] ?? 0)))).catch(() => setLevel(0));
  }, [loadProjects]);

  const loadLayer = useCallback(async () => {
    if (!pid) return;
    try { setLayer(await api<Layer>(`/workspaces/${ws}/text2sql/semantic?project_id=${pid}`)); setLayerErr(''); }
    catch (e) { setLayerErr(errMsg(e)); }
  }, [ws, pid]);
  useEffect(() => { setLayer(null); setLayerErr(''); loadLayer(); }, [loadLayer]);

  if (err) return <ErrorBox text={err} onRetry={loadProjects} />;
  if (!projects) return <Loading what="Loading your databases" />;
  if (projects.length === 0) {
    return (
      <section className="card"><h3>Ask your databases</h3>
        <div className="empty">No database has been connected to this workspace yet.<br />
          <Link href={`/w/${ws}/data`}>Connect one on the Data tab</Link>, then come back to ask questions about it.</div>
      </section>
    );
  }
  const project = projects.find((p) => p.id === pid) ?? projects[0];

  return (
    <div>
      <div className="toolbar">
        <label>Database{' '}
          <select value={project.id} onChange={(e) => setPid(e.target.value)}>
            {projects.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.included} tables)</option>)}
          </select></label>
        <div className="seg" role="tablist" aria-label="Ask your databases sections" style={{ margin: 0, minWidth: 380 }}>
          <button type="button" role="tab" aria-selected={tab === 'ask'} className={tab === 'ask' ? 'on' : ''} onClick={() => setTab('ask')}>Ask</button>
          <button type="button" role="tab" aria-selected={tab === 'layer'} className={tab === 'layer' ? 'on' : ''} onClick={() => setTab('layer')}>
            Business terms and measures</button>
        </div>
        <div className="spacer" />
        <Link href={`/w/${ws}/data`} className="small">Manage database mappings</Link>
      </div>
      {!project.connection && <div className="banner warn-banner" style={{ marginBottom: 12 }}>This mapping has no saved database connection,
        so questions cannot be run against it. Choose a connection for it on the Data tab.</div>}
      {tab === 'ask' ? <AskTab key={project.id} ws={ws} project={project} layer={layerErr ? null : layer} />
        : <LayerTab key={project.id} ws={ws} project={project} layer={layer} err={layerErr} reload={loadLayer} level={level}
          change={(fn) => setLayer((l) => (l ? fn(l) : l))} />}
    </div>
  );
}
