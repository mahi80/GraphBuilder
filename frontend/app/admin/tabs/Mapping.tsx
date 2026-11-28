'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, post, put } from '@/lib/api';
import { errMsg } from '@/lib/util';
import {
  ConfigResp, ContentRules, deepClone, MetadataMap, MetaEntity, MetaRelation, normMeta, SourcesFile, srcName, TestResult,
} from '../types';
import { ErrorBox, FieldPick, FillBar, Loading, Section, useConfirm } from '../ui';
import { gatedSave, withForce, type GateResult } from '../gate';

type Preview = { sampled: number; fill: Record<string, number>; entities: { class: string; name: string; count: number }[];
  relations: { source: string; relation: string; target: string; count: number }[];
  content: { class: string; name: string; count: number }[]; xrefs: { text: string; count: number }[]; warnings: string[] };

const EMPTY_META: MetadataMap = { entities: [], topic: null, relations: [], content: null };
const COMMON_CLASSES = ['Product', 'Application', 'Command', 'TaskEnvironment', 'Book', 'Chapter', 'Topic', 'Task', 'Concept',
  'Reference', 'Standard', 'MenuPath', 'Term', 'UIElement'];
const TOPIC_CLASSES = ['Task', 'Concept', 'Reference', 'Topic'];
const CONTENT_CLASSES = ['Standard', 'MenuPath', 'Term', 'UIElement'];

const list = (s: string) => s.split(',').map((x) => x.trim()).filter(Boolean);

/** Drop relations whose ends are no longer mapped (the backend rejects them). */
function prune(m: MetadataMap): [MetadataMap, number] {
  const known = new Set([...m.entities.map((e) => e.field), ...(m.topic ? ['topic'] : [])]);
  const relations = m.relations.filter((r) => known.has(r.from) && known.has(r.to));
  return [{ ...m, relations }, m.relations.length - relations.length];
}

function TopTable({ rows, cols, empty }: { rows: (string | number)[][]; cols: string[]; empty: string }) {
  if (!rows.length) return <p className="muted small">{empty}</p>;
  return (
    <table className="tbl"><thead><tr>{cols.map((c) => <th key={c}>{c}</th>)}</tr></thead>
      <tbody>{rows.slice(0, 30).map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{v}</td>)}</tr>)}</tbody></table>
  );
}

export default function MappingTab() {
  const [resp, setResp] = useState<ConfigResp | null>(null);
  const [draft, setDraft] = useState<SourcesFile | null>(null);
  const [err, setErr] = useState('');
  const [sel, setSel] = useState('');
  const [fields, setFields] = useState<Record<string, TestResult>>({});
  const [busy, setBusy] = useState('');
  const [sample, setSample] = useState(200);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [note, setNote] = useState('');
  const [tier1, setTier1] = useState('');
  const [tier2, setTier2] = useState('');
  const [contentStash, setContentStash] = useState<ContentRules | null>(null);
  const { ask, dialog } = useConfirm();

  const load = useCallback(async () => {
    try {
      const r = await api<ConfigResp>('/admin/rag/config');
      const c = deepClone(r.config);
      c.metadata = normMeta(c.metadata);
      c.indexes = (c.indexes ?? []).map((x) => ({ ...x, metadata: normMeta(x.metadata) }));
      setResp(r); setDraft(c); setErr(''); setPreview(null);
      setTier1((c.seed_tiers?.[0] ?? []).join(', ')); setTier2((c.seed_tiers?.slice(1).flat() ?? []).join(', '));
      setSel((s) => s && c.indexes.some((x) => srcName(x) === s) ? s : c.indexes[0] ? srcName(c.indexes[0]) : '');
    } catch (e) { setErr(errMsg(e)); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const idxPos = draft ? draft.indexes.findIndex((x) => srcName(x) === sel) : -1;
  const idx = draft && idxPos >= 0 ? draft.indexes[idxPos] : null;
  const perIndex = !!idx?.metadata;
  const meta: MetadataMap = (perIndex ? idx?.metadata : draft?.metadata) ?? EMPTY_META;
  const fieldMap = idx?.fields ?? draft?.fields;
  const tr = fields[sel];
  const opts = useMemo(() => (tr?.fields ?? []).filter((f) => f.retrievable !== false && !f.dimensions).map((f) => f.name), [tr]);

  const loadFields = useCallback(async (name: string, force = false) => {
    if (!draft) return;
    const x = draft.indexes.find((i) => srcName(i) === name);
    if (!(x?.index || x?.jsonl) || (!force && fields[name])) return;
    setBusy('fields');
    try {
      const r = await post<TestResult>('/admin/rag/test-connection', x.jsonl && !x.index ? { source: name } : { index: x.index, endpoint: x.endpoint || '' });
      setFields((m) => ({ ...m, [name]: r }));
      if (!r.ok) toast(`${name}: ${r.error || 'could not read the index'}`, 'err');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }, [draft, fields]);
  useEffect(() => { if (sel) loadFields(sel); }, [sel]); // eslint-disable-line react-hooks/exhaustive-deps

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!draft || !resp) return <Loading what="Loading the mapping" />;
  if (!draft.indexes.length) return <div className="card empty">Add an index in the Connections tab first.</div>;

  function setMeta(m: MetadataMap) {
    if (!draft) return;
    const [clean, dropped] = prune(m);
    if (dropped) toast(`${dropped} link${dropped > 1 ? 's' : ''} removed because a field is no longer mapped`, 'info');
    const d = { ...draft };
    if (perIndex && idxPos >= 0) d.indexes = d.indexes.map((x, i) => i === idxPos ? { ...x, metadata: clean } : x);
    else d.metadata = clean;
    setDraft(d); setPreview(null);
  }
  function setTitleField(f: string) {
    if (!draft) return;
    if (idx?.fields && idxPos >= 0) setDraft({ ...draft, indexes: draft.indexes.map((x, i) => i === idxPos ? { ...x, fields: { ...x.fields!, title: f } } : x) });
    else setDraft({ ...draft, fields: { ...draft.fields, title: f } });
    setPreview(null);
  }
  function setScope(only: boolean) {
    if (!draft || idxPos < 0) return;
    if (only) {
      setDraft({ ...draft, indexes: draft.indexes.map((x, i) => i === idxPos ? { ...x, metadata: deepClone(draft.metadata ?? EMPTY_META) } : x) });
    } else {
      ask(<>Use the shared mapping for <b>{sel}</b>? Its own mapping will be removed when you save.</>, () => {
        setDraft({ ...draft, indexes: draft.indexes.map((x, i) => i === idxPos ? { ...x, metadata: null } : x) });
      }, { yes: 'Use shared mapping' });
    }
  }

  const entityOf = (cls: string) => meta.entities.find((e) => e.class === cls);
  const book = entityOf('Book');
  const chapter = entityOf('Chapter');

  function ensureRel(rels: MetaRelation[], r: MetaRelation) {
    return rels.some((x) => x.from === r.from && x.relation === r.relation && x.to === r.to) ? rels : [...rels, r];
  }
  function setTopic(f: string) {
    if (!f) { setMeta({ ...meta, topic: null, content: null }); if (meta.content) setContentStash(meta.content); return; }
    const t = { name: fieldMap?.title || 'title', type: '', ...(meta.topic ?? {}), id: f };
    let relations = meta.relations;
    if (chapter) relations = ensureRel(relations, { from: 'topic', relation: 'inChapter', to: chapter.field });
    setMeta({ ...meta, topic: t, relations });
  }
  function setType(f: string) {
    if (meta.topic) setMeta({ ...meta, topic: { ...meta.topic, type: f } });
  }
  function setBook(f: string) {
    const rest = meta.entities.filter((e) => e.class !== 'Book');
    const ents: MetaEntity[] = f ? [...rest, { ...(book ?? {}), field: f, class: 'Book' }] : rest;
    let relations = meta.relations;
    if (f && chapter) relations = ensureRel(relations.filter((r) => r.relation !== 'inBook'), { from: chapter.field, relation: 'inBook', to: f });
    setMeta({ ...meta, entities: ents, relations });
  }
  function setChapter(f: string) {
    const rest = meta.entities.filter((e) => e.class !== 'Chapter');
    const scope = book ? (book.scope || book.field) : '';
    const ents: MetaEntity[] = f ? [...rest, { ...(chapter ?? {}), field: f, class: 'Chapter', scope: chapter?.scope || scope }] : rest;
    let relations = meta.relations.filter((r) => !(r.relation === 'inBook' || r.relation === 'inChapter'));
    if (f && book) relations = ensureRel(relations, { from: f, relation: 'inBook', to: book.field });
    if (f && meta.topic) relations = ensureRel(relations, { from: 'topic', relation: 'inChapter', to: f });
    setMeta({ ...meta, entities: ents, relations });
  }
  function setEntity(i: number, patch: Partial<MetaEntity>) {
    setMeta({ ...meta, entities: meta.entities.map((e, j) => {
      if (j !== i) return e;
      const n = { ...e, ...patch };
      if (!n.scope) delete n.scope;
      return n;
    }) });
  }
  function setContent(on: boolean, whenV?: string) {
    if (on) setMeta({ ...meta, content: { ...(meta.content ?? contentStash ?? {}), when: whenV ?? meta.content?.when ?? 'always' } });
    else { if (meta.content) setContentStash(meta.content); setMeta({ ...meta, content: null }); }
  }
  function suggestTiers() {
    const cls = Array.from(new Set(meta.entities.map((e) => e.class).filter(Boolean)));
    const first = [...(meta.topic ? TOPIC_CLASSES : []), ...cls.filter((c) => c === 'Chapter' || c === 'Book')];
    const second = [...(meta.content ? CONTENT_CLASSES : []), ...cls.filter((c) => !first.includes(c))];
    setTier1(first.join(', ')); setTier2(second.join(', '));
  }

  function build(): SourcesFile {
    const tiers = [list(tier1), list(tier2)].filter((t) => t.length);
    return { ...draft!, seed_tiers: tiers };
  }

  async function runPreview() {
    if (busy) return;
    setBusy('preview');
    try { setPreview(await post<Preview>('/admin/rag/mapping-preview', { source: sel, sample, config: build() })); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }
  async function save() {
    if (busy) return;
    setBusy('save');
    try {
      const config = build();
      await gatedSave((force) => put<{ version: number; gate?: GateResult }>(withForce('/admin/rag/config', force), { config, note: note.trim() || 'mapping' }),
        ask, async (r) => { toast(`Mapping saved (version ${r.version}). Run a sync to apply it to the graph.`); setNote(''); await load(); });
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  const classes = Array.from(new Set([...COMMON_CLASSES, ...meta.entities.map((e) => e.class)])).filter(Boolean);
  const endpoints = [...(meta.topic ? ['topic'] : []), ...meta.entities.map((e) => e.field)].filter(Boolean);

  return (
    <div>
      <p className="muted small page-intro">The mapping decides what goes into the graph without any AI: values in index fields become things
        (books, chapters, applications, ...) and fields on the same chunk become links between them. Try it with &ldquo;Preview&rdquo;
        before saving; nothing is imported until the next sync.</p>

      <Section title="1. Pick an index to work with" help="Its field list fills the dropdowns below, and the preview reads a sample from it.">
        <div className="toolbar">
          <select aria-label="Index" value={sel} onChange={(e) => { setSel(e.target.value); setPreview(null); }}>
            {draft.indexes.map((x) => <option key={srcName(x)} value={srcName(x)}>{srcName(x)}{x.product ? ` · ${x.product} ${x.version}` : ''}</option>)}
          </select>
          <button className="ghost small-btn" disabled={!!busy} onClick={() => loadFields(sel, true)}>{busy === 'fields' ? 'Reading fields…' : 'Reload fields'}</button>
          <span className="hint">{tr ? (tr.ok ? `${opts.length} fields found` : 'could not read fields: type names instead') : ''}</span>
        </div>
        {tr && !tr.ok && <p className="err-small">{tr.error}{tr.hint ? ` · ${tr.hint}` : ''}</p>}
        <div className="row wrap">
          <label className="small"><input type="radio" name="scope" checked={!perIndex} onChange={() => perIndex && setScope(false)} /> Same mapping for every index (recommended)</label>
          <label className="small"><input type="radio" name="scope" checked={perIndex} onChange={() => !perIndex && setScope(true)} /> A separate mapping just for {sel}</label>
        </div>
      </Section>

      <Section title="2. Structure" help="Which fields hold the page title, the topic it belongs to, its type, and the book and chapter.">
        <div className="form-grid">
          <label>Title field<FieldPick label="Title field" value={fieldMap?.title ?? ''} options={opts} onChange={setTitleField} allowEmpty={false} />
            <span className="hint">the heading of each page or topic</span></label>
          <label>Topic id field<FieldPick label="Topic id field" value={meta.topic?.id ?? ''} options={opts} onChange={setTopic} emptyText="(no topics)" />
            <span className="hint">all chunks of one topic share it; each topic becomes one node</span></label>
          <label>Topic type field<FieldPick label="Topic type field" value={meta.topic?.type ?? ''} options={opts} onChange={setType} />
            <span className="hint">{meta.topic ? 'e.g. task / concept / reference' : 'choose a topic id field first'}</span></label>
          <label>Book field<FieldPick label="Book field" value={book?.field ?? ''} options={opts} onChange={setBook} />
            <span className="hint">e.g. book_title</span></label>
          <label>Chapter field<FieldPick label="Chapter field" value={chapter?.field ?? ''} options={opts} onChange={setChapter} />
            <span className="hint">chapters are linked to their book and topics to their chapter automatically</span></label>
        </div>
      </Section>

      <Section title="3. Other fields that become graph entities" help="Each row: the values in this field become entities of this class. Scope keeps same-named values apart (e.g. chapter names within a book)."
        right={<button className="ghost small-btn" onClick={() => setMeta({ ...meta, entities: [...meta.entities, { field: '', class: '' }] })}>+ Add field</button>}>
        {meta.entities.length === 0 ? <p className="muted small">No fields mapped yet.</p> : (
          <table className="tbl">
            <thead><tr><th>Index field</th><th>Becomes class</th><th>Scope (optional)</th><th /></tr></thead>
            <tbody>{meta.entities.map((e, i) => (
              <tr key={i}>
                <td><FieldPick label={`Field for row ${i + 1}`} value={e.field} options={opts} onChange={(v) => setEntity(i, { field: v })} emptyText="(choose)" /></td>
                <td><input aria-label={`Class for row ${i + 1}`} list="adm-classes" value={e.class} placeholder="Application"
                  onChange={(ev) => setEntity(i, { class: ev.target.value.replace(/\s+/g, '') })} /></td>
                <td><FieldPick label={`Scope for row ${i + 1}`} value={e.scope ?? ''} options={opts} onChange={(v) => setEntity(i, { scope: v })} emptyText="(none)" /></td>
                <td><button className="ghost small-btn" aria-label={`Remove row ${i + 1}`} onClick={() => setMeta({ ...meta, entities: meta.entities.filter((_, j) => j !== i) })}>Remove</button></td>
              </tr>))}</tbody>
          </table>)}
        <datalist id="adm-classes">{classes.map((c) => <option key={c} value={c} />)}</datalist>
        <h4>Links between fields <span className="hint">(e.g. a command is availableIn an application)</span></h4>
        {meta.relations.length === 0 && <p className="muted small">No links yet.</p>}
        {meta.relations.map((r, i) => (
          <div className="row" key={i}>
            <select aria-label={`Link ${i + 1} from`} value={r.from} onChange={(e) => setMeta({ ...meta, relations: meta.relations.map((x, j) => j === i ? { ...x, from: e.target.value } : x) })}>
              {endpoints.map((f) => <option key={f} value={f}>{f}</option>)}</select>
            <input aria-label={`Link ${i + 1} name`} value={r.relation} placeholder="relation, e.g. partOf"
              onChange={(e) => setMeta({ ...meta, relations: meta.relations.map((x, j) => j === i ? { ...x, relation: e.target.value.replace(/\s+/g, '') } : x) })} />
            <select aria-label={`Link ${i + 1} to`} value={r.to} onChange={(e) => setMeta({ ...meta, relations: meta.relations.map((x, j) => j === i ? { ...x, to: e.target.value } : x) })}>
              {endpoints.map((f) => <option key={f} value={f}>{f}</option>)}</select>
            <button className="ghost small-btn" aria-label={`Remove link ${i + 1}`} onClick={() => setMeta({ ...meta, relations: meta.relations.filter((_, j) => j !== i) })}>Remove</button>
          </div>))}
        <button className="ghost small-btn" disabled={endpoints.length < 2}
          onClick={() => setMeta({ ...meta, relations: [...meta.relations, { from: endpoints[0], relation: 'relatedTo', to: endpoints[1] }] })}>+ Add link</button>
      </Section>

      <Section title="4. Extract from text" help="Finds standards (e.g. ISO 26262), UI names and cross-references inside the chunk text. Useful when index fields are empty. No AI is used.">
        <label className="check"><input type="checkbox" checked={!!meta.content} disabled={!meta.topic} onChange={(e) => setContent(e.target.checked)} />
          {' '}Extract from text (standards, UI names, cross-references)</label>
        {!meta.topic && <p className="hint">Needs a topic id field (step 2): text entities are attached to the chunk&apos;s topic.</p>}
        {meta.content && (
          <label className="small">Use it for
            <select value={meta.content.when} onChange={(e) => setContent(true, e.target.value)}>
              <option value="always">every chunk</option>
              <option value="no_metadata">only chunks whose mapped fields are empty</option>
            </select></label>)}
      </Section>

      <Section title="5. Search order for questions" help="When someone asks a question, the graph first looks for names in these classes; the second list is only searched if the first finds too few."
        right={<button className="ghost small-btn" onClick={suggestTiers}>Suggest</button>}>
        <div className="form-grid">
          <label>Look up first (comma-separated classes)<input value={tier1} placeholder="Task, Concept, Topic, Chapter, Book" onChange={(e) => { setTier1(e.target.value); setPreview(null); }} /></label>
          <label>Then, if too few found<input value={tier2} placeholder="Standard, Term, Command, Application" onChange={(e) => { setTier2(e.target.value); setPreview(null); }} /></label>
        </div>
      </Section>

      <Section title="6. Preview and save" help="Preview reads a sample from the selected index with your unsaved mapping. Saving creates a new catalog version.">
        <div className="toolbar">
          <label className="small">Sample size
            <select value={sample} onChange={(e) => setSample(Number(e.target.value))}>
              {[50, 200, 500, 1000].map((n) => <option key={n} value={n}>{n} chunks</option>)}</select></label>
          <button className="secondary" disabled={!!busy || !sel} onClick={runPreview}>{busy === 'preview' ? 'Reading sample…' : 'Preview'}</button>
          <div className="spacer" />
          <input style={{ width: 260 }} aria-label="Note for this save" placeholder="What changed? (optional)" value={note} onChange={(e) => setNote(e.target.value)} />
          <button className="ghost" disabled={!!busy} onClick={load}>Discard changes</button>
          <button disabled={!!busy} onClick={save}>{busy === 'save' ? 'Saving…' : 'Save mapping'}</button>
        </div>
        {busy === 'preview' && <Loading what="Reading a sample from the index" />}
        {preview && (
          <div>
            <p className="small">Read <b>{preview.sampled}</b> chunks from {sel}.</p>
            {preview.warnings.length > 0 && <div className="preflight pf-warn"><ul>{preview.warnings.map((w) => <li key={w} className="pf-warn"><span className="pf-mark">!</span>{w}</li>)}</ul></div>}
            <div className="grid2" style={{ marginTop: 10 }}>
              <div>
                <h4>How often each field has a value</h4>
                {Object.keys(preview.fill).length === 0 ? <p className="muted small">No mapped fields.</p> : (
                  <table className="tbl"><tbody>{Object.entries(preview.fill).map(([k, v]) => (
                    <tr key={k}><td className="mono">{k}</td><td><FillBar value={v} label={`${k}: ${Math.round(v * 100)}% filled`} /></td></tr>))}</tbody></table>)}
                <h4>Entities found <span className="hint">({preview.entities.length})</span></h4>
                <TopTable cols={['Class', 'Name', 'Chunks']} rows={preview.entities.map((e) => [e.class, e.name, e.count])} empty="None from fields." />
                <h4>From the text <span className="hint">({preview.content.length})</span></h4>
                <TopTable cols={['Class', 'Name', 'Chunks']} rows={preview.content.map((e) => [e.class, e.name, e.count])}
                  empty={meta.content ? 'Nothing found in the text.' : 'Text extraction is off.'} />
              </div>
              <div>
                <h4>Links found <span className="hint">({preview.relations.length})</span></h4>
                <TopTable cols={['From', 'Link', 'To', 'Chunks']} rows={preview.relations.map((r) => [r.source, r.relation, r.target, r.count])} empty="No links." />
                <h4>Cross-references <span className="hint">({preview.xrefs.length})</span></h4>
                <TopTable cols={['Link text', 'Times']} rows={preview.xrefs.map((x) => [x.text, x.count])} empty="None found." />
              </div>
            </div>
          </div>)}
      </Section>
      {dialog}
    </div>
  );
}
