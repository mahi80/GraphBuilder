'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, post, put } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { download, pct, type RagSource } from '../types';
import { Section } from '../ui';

type Item = { question: string; product?: string; version?: string; relevant: string[];
  expect?: 'answerable' | 'unanswerable'; origin?: string; source_title?: string };
type Run = { mode: string; recall: number; mrr: number; ndcg: number | null; parent_recall: number; parent_mrr: number;
  silent_error: number | null; abstain_accuracy: number | null; answered: number | null; false_abstain: number | null };
type EvalResp = { questions: number; k: number; runs: Run[]; best: string; report_markdown?: string; saved_as_set?: number };
type GenResp = { items: Item[]; answerable: number; unanswerable: number; chunks_sampled: number;
  dropped: Record<string, number | string>; note: string; saved_as_set?: number };
type EvalSet = { items: Item[]; count: number; k: number; gate: 'off' | 'warn' | 'block'; sample: number; tolerance: number; max_lost: number };

const MAX = 500;
const EXAMPLE = [
  { question: 'How do I sign a document?', product: 'ALM', version: '2612', relevant: ['techdocs-alm-2612:topic_123_chunk_0'] },
  { question: 'Which standards does the electronic signature workflow support?', product: 'ALM', version: '2612',
    relevant: ['techdocs-alm-2612:topic_456_chunk_2', 'techdocs-alm-2612:topic_456_chunk_3'] },
  { question: 'Does it support ISO 13485 design controls?', product: 'ALM', version: '2612', expect: 'unanswerable' },
].map((x) => JSON.stringify(x)).join('\n') + '\n';

const toJsonl = (items: Item[]) => items.map((x) => JSON.stringify(x)).join('\n') + '\n';

function parse(text: string): { items: Item[]; errors: string[] } {
  const items: Item[] = [];
  const errors: string[] = [];
  text.split(/\r?\n/).forEach((line, i) => {
    if (!line.trim()) return;
    let o: unknown;
    try { o = JSON.parse(line); } catch { errors.push(`line ${i + 1}: not valid JSON`); return; }
    if (!o || typeof o !== 'object' || Array.isArray(o)) { errors.push(`line ${i + 1}: must be an object {...}`); return; }
    const r = o as Record<string, unknown>;
    if (typeof r.question !== 'string' || !r.question.trim()) { errors.push(`line ${i + 1}: "question" is missing`); return; }
    const unans = r.expect === 'unanswerable';
    const rel = Array.isArray(r.relevant) ? r.relevant : [];
    if (!rel.every((x) => typeof x === 'string' && x.trim()) || (!unans && !rel.length)) {
      errors.push(`line ${i + 1}: "relevant" must list "index:chunk_id" strings (or set "expect": "unanswerable")`); return;
    }
    items.push({ question: r.question.trim(), relevant: rel as string[], ...(unans ? { expect: 'unanswerable' } : {}),
      ...(typeof r.product === 'string' && r.product ? { product: r.product } : {}),
      ...(typeof r.version === 'string' && r.version ? { version: r.version } : {}) });
  });
  return { items, errors };
}

type Metric = Exclude<keyof Run, 'mode'>;
// [key, label, help, lower is better]
const METRICS: [Metric, string, string, boolean][] = [
  ['recall', 'Recall', 'share of the right chunks found in the top k', false],
  ['mrr', 'MRR', 'how high the first right chunk ranks (1 = always first)', false],
  ['parent_recall', 'Page recall', 'like recall, but any chunk of the right page counts', false],
  ['parent_mrr', 'Page MRR', 'like MRR, by page', false],
  ['silent_error', 'Silent errors', 'marked "covered" but the right chunk is missing, or an unanswerable question was answered: lower is better', true],
  ['abstain_accuracy', 'Abstention', 'unanswerable questions correctly marked "not covered"', false],
];

export default function EvaluateTab() {
  const [file, setFile] = useState('');
  const [items, setItems] = useState<Item[]>([]);
  const [errors, setErrors] = useState<string[]>([]);
  const [k, setK] = useState(8);
  const [compare, setCompare] = useState(true);
  const [saveSet, setSaveSet] = useState(false);
  const [busy, setBusy] = useState('');
  const [res, setRes] = useState<EvalResp | null>(null);
  const [srcs, setSrcs] = useState<RagSource[]>([]);
  const [gen, setGen] = useState({ source: '', n: 30, unanswerable: 6 });
  const [genRes, setGenRes] = useState<GenResp | null>(null);
  const [evalSet, setEvalSet] = useState<EvalSet | null>(null);
  const ref = useRef<HTMLInputElement>(null);

  const loadSet = useCallback(async () => {
    try { setEvalSet(await api<EvalSet>('/admin/rag/eval/set')); } catch { /* shown as unknown */ }
  }, []);
  useEffect(() => {
    loadSet();
    api<RagSource[]>('/rag/sources').then((s) => {
      const on = s.filter((x) => x.enabled);
      setSrcs(on);
      setGen((g) => ({ ...g, source: g.source || on[0]?.name || '' }));
    }).catch(() => setSrcs([]));
  }, [loadSet]);

  async function pick(f: File | undefined) {
    if (!f) return;
    try {
      const p = parse(await f.text());
      setFile(f.name); setItems(p.items); setErrors(p.errors); setRes(null);
      if (!p.items.length) toast('No usable questions in that file', 'err');
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function run() {
    if (busy || !items.length) return;
    if (items.length > MAX) { toast(`At most ${MAX} questions per run: your file has ${items.length}`, 'err'); return; }
    setBusy('eval');
    try {
      const r = await post<EvalResp>('/admin/rag/eval', { items, k, compare, save_as_set: saveSet });
      setRes(r);
      if (r.saved_as_set) { toast(`Saved ${r.saved_as_set} questions as the regression set`); loadSet(); }
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function generate() {
    if (busy || !gen.source) return;
    setBusy('gen');
    try {
      const r = await post<GenResp>('/admin/rag/eval/generate', gen);
      setGenRes(r);
      toast(`${r.answerable} answerable + ${r.unanswerable} unanswerable questions written`);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  function useGenerated() {
    if (!genRes) return;
    setItems(genRes.items); setErrors([]); setFile(`generated from ${gen.source}`); setRes(null);
    if (ref.current) ref.current.value = '';
    toast('Loaded into the evaluation: review a sample, then run it');
  }

  async function saveAsSet(list: Item[]) {
    if (busy || !list.length) return;
    setBusy('set');
    try { const r = await put<{ count: number }>('/admin/rag/eval/set', { items: list, k }); toast(`Regression set saved (${r.count} questions)`); await loadSet(); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  const best: Partial<Record<Metric, number>> = res ? Object.fromEntries(METRICS.map(([m, , , low]) => {
    const vals = res.runs.map((r) => r[m]).filter((v): v is number => v != null);
    return [m, vals.length ? (low ? Math.min(...vals) : Math.max(...vals)) : undefined];
  })) : {};
  const nUnans = items.filter((x) => x.expect === 'unanswerable').length;

  return (
    <div className="grid2 wide-left">
      <div>
        <Section title="1. Get test questions" help="No time to write questions? The app picks chunks from an index and your company's AI model writes the question each chunk answers; that chunk becomes the correct answer. It also adds questions the documentation should NOT answer, to test 'not covered by the docs'.">
          <div className="toolbar">
            <label className="small">Index
              <select value={gen.source} onChange={(e) => setGen({ ...gen, source: e.target.value })} aria-label="Index to write questions from">
                {srcs.map((s) => <option key={s.name} value={s.name}>{s.product} {s.version} · {s.name}</option>)}
              </select></label>
            <label className="small">Questions
              <input type="number" min={1} max={100} value={gen.n} onChange={(e) => setGen({ ...gen, n: Math.max(1, Math.min(100, Number(e.target.value) || 1)) })} style={{ width: 70 }} /></label>
            <label className="small">Not covered
              <input type="number" min={0} max={50} value={gen.unanswerable} onChange={(e) => setGen({ ...gen, unanswerable: Math.max(0, Math.min(50, Number(e.target.value) || 0)) })} style={{ width: 60 }} /></label>
            <div className="spacer" />
            <button disabled={!!busy || !gen.source} onClick={generate}>{busy === 'gen' ? 'Writing questions…' : 'Generate questions'}</button>
          </div>
          {genRes && (
            <div className="small">
              <p><b>{genRes.answerable}</b> answerable and <b>{genRes.unanswerable}</b> unanswerable questions from {genRes.chunks_sampled} chunks.
                {' '}Dropped: {Object.entries(genRes.dropped).filter(([, v]) => v).map(([kk, v]) => `${kk} ${v}`).join(', ') || 'none'}.</p>
              <p className="hint">{genRes.note}</p>
              <details><summary>Preview</summary>
                <table className="tbl"><thead><tr><th>Question</th><th>Expected</th><th>Written from</th></tr></thead>
                  <tbody>{genRes.items.slice(0, 40).map((x) => (
                    <tr key={x.question}><td>{x.question}</td><td>{x.expect === 'unanswerable' ? 'not covered' : 'answer'}</td>
                      <td className="muted">{x.source_title ?? x.origin}</td></tr>))}</tbody></table></details>
              <div className="toolbar">
                <button onClick={useGenerated} disabled={!!busy}>Use in the evaluation</button>
                <button className="secondary" onClick={() => download(`eval-${gen.source}.jsonl`, toJsonl(genRes.items), 'application/jsonl')}>Download (to review / edit)</button>
                <button className="secondary" disabled={!!busy} onClick={() => saveAsSet(genRes.items)}>Save as regression set</button>
              </div>
            </div>)}
        </Section>

        <Section title="2. Measure search quality" help="Upload real or generated questions with the chunks that answer them. The app searches for each question and scores how often the right chunks come back near the top, how often it answers with the wrong chunks without noticing (silent errors), and whether it says 'not covered' when it should.">
          <label className="drop">
            <span className="drop-icon">⇪</span>{file ? <>Loaded <b>{file}</b>: choose a file to replace it</> : 'Choose a .jsonl file with your questions'}
            <input ref={ref} type="file" accept=".jsonl,.json,.txt,application/jsonl" aria-label="Questions file (JSONL)" onChange={(e) => pick(e.target.files?.[0])} />
          </label>
          {items.length > 0 && (
            <p className="small"><b>{items.length}</b> question{items.length === 1 ? '' : 's'} ready{nUnans ? ` (${nUnans} expected "not covered")` : ''}
              {errors.length ? <span className="warn"> · {errors.length} line{errors.length > 1 ? 's' : ''} skipped</span> : ''}
              {items.length > MAX && <span className="err-small"> · too many: at most {MAX}</span>}</p>)}
          {errors.length > 0 && (
            <details><summary className="small warn">Show skipped lines</summary>
              <ul className="small">{errors.slice(0, 50).map((e) => <li key={e}>{e}</li>)}{errors.length > 50 && <li>… and {errors.length - 50} more</li>}</ul></details>)}
          <div className="toolbar">
            <label className="small">Look at the top
              <select value={k} onChange={(e) => setK(Number(e.target.value))}>{[3, 5, 8, 10, 20].map((n) => <option key={n} value={n}>{n} results</option>)}</select></label>
            <label className="small"><input type="checkbox" checked={compare} onChange={(e) => setCompare(e.target.checked)} /> Compare search modes</label>
            <label className="small"><input type="checkbox" checked={saveSet} onChange={(e) => setSaveSet(e.target.checked)} /> Also save as regression set</label>
            <div className="spacer" />
            <button disabled={!!busy || !items.length || items.length > MAX} onClick={run}>{busy === 'eval' ? 'Evaluating…' : 'Run evaluation'}</button>
          </div>
          {busy === 'eval' && <p className="hint">Each question is searched {compare ? 'once per mode' : 'once'}; this can take a few minutes.</p>}
        </Section>
        {res && (
          <Section title="Results" help={`${res.questions} questions, top ${res.k} results. The best value per column is green (lowest for silent errors).`}>
            <table className="tbl">
              <thead><tr><th>Mode</th>{METRICS.map(([m, l, h]) => <th key={m} title={h}>{l}</th>)}</tr></thead>
              <tbody>{res.runs.map((r) => (
                <tr key={r.mode} className={r.mode === res.best ? 'best' : ''}>
                  <td>{r.mode}{r.mode === res.best && <span className="tag">best</span>}</td>
                  {METRICS.map(([m]) => <td key={m} className={r[m] != null && r[m] === best[m] && res.runs.length > 1 ? 'ok' : ''}>{pct(r[m])}</td>)}
                </tr>))}</tbody>
            </table>
            {res.report_markdown && (
              <p style={{ marginTop: 10 }}>
                <button className="secondary" onClick={() => download('retrieval-ab-report.md', res.report_markdown ?? '', 'text/markdown')}>
                  Download A/B report (per question, silent errors, not-covered questions)
                </button>
              </p>
            )}
            <ul className="hint">{METRICS.map(([m, l, h]) => <li key={m}><b>{l}</b>: {h}</li>)}</ul>
          </Section>)}
      </div>
      <div>
        <Section title="Regression check" help="Every change to the index catalog is first tested against this question set: if questions that used to find their chunk lose it, or silent errors rise, the change is reported (or blocked).">
          {evalSet ? (
            <div className="small">
              <p>{evalSet.count ? <><b>{evalSet.count}</b> questions saved (each check uses up to {evalSet.sample}).</> : 'No regression set saved yet.'}</p>
              <p>Mode: <b>{evalSet.gate === 'block' ? 'block failing changes' : evalSet.gate === 'warn' ? 'warn, but save' : 'off'}</b>
                {' '}· tolerance {pct(evalSet.tolerance, 1)} · questions allowed to lose their chunk: {evalSet.max_lost}</p>
              <p className="muted">Change the mode with the setting GB_CHANGE_GATE (off, warn, block) in Terraform extra_env.</p>
              <div className="toolbar">
                <button className="secondary" disabled={!!busy || !items.length} onClick={() => saveAsSet(items)}>Save loaded questions as the set</button>
                {evalSet.count > 0 && <button className="secondary" onClick={() => download('regression-set.jsonl', toJsonl(evalSet.items), 'application/jsonl')}>Download set</button>}
              </div>
              <p className="muted">It sees changes that act at search time (indexes, filters, fields, aliases). Mapping changes reach the graph after the next sync: re-run the evaluation then.</p>
            </div>) : <p className="small muted">Loading…</p>}
        </Section>
        <Section title="File format" help="One question per line (JSON Lines). product and version are optional.">
          <pre className="howto prompt-pre">{`{"question": "How do I ...?",
 "product": "ALM", "version": "2612",
 "relevant": ["<index>:<chunk_id>", ...]}
{"question": "...", "expect": "unanswerable"}`}</pre>
          <p className="small"><code>relevant</code> lists the chunks that answer the question, as <code>index name:chunk id</code>.
            Add questions the documentation should <i>not</i> answer with <code>&quot;expect&quot;: &quot;unanswerable&quot;</code>.</p>
          <p className="small">Up to {MAX} questions per run. 30–50 real questions, or 100+ generated ones reviewed by an expert, are enough to compare settings.</p>
          <button className="secondary" onClick={() => download('eval-questions-example.jsonl', EXAMPLE, 'application/jsonl')}>Download example file</button>
        </Section>
      </div>
    </div>
  );
}
