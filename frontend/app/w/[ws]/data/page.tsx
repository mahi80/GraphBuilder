'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, Job, notifyChanged, post, put } from '@/lib/api';
import { errMsg } from '@/lib/util';

type ColumnMap = { column: string; property: string; datatype: string; include: boolean; reason: string };
type RelationMap = { columns: string[]; ref_table: string; ref_columns: string[]; relation: string; include: boolean };
type TableMap = {
  table: string; class_name: string; new_class: boolean; parent: string | null; subject_columns: string[];
  label_column: string | null; include: boolean; matched_by: string; columns: ColumnMap[]; relations: RelationMap[];
};
type Mapping = { base_iri: string; tables: TableMap[] };
type SrcTable = { name: string; description: string; columns: { name: string; data_type: string }[]; glossary: string[]; classifications: string[] };
type Summary = { id: string; name: string; origin: string; location: string; connection: string; tables: number; included: number; new_classes: number; last_run: any };
type Detail = Summary & { mapping: Mapping; snapshot: { tables: SrcTable[] } };
type Config = { sources: string[]; openmetadata_url: string; openmetadata_token_set: boolean };

const MATCH: Record<string, string> = { glossary: '📘 glossary', name: '🔤 name', llm: '🤖 LLM', new: '✨ new class' };
const DATATYPES = ['string', 'integer', 'float', 'boolean', 'date'];

async function download(path: string, fallback: string) {
  // fetch with the same auth as API calls, then save as a file
  const r = await fetch(`/api${path}`, { credentials: 'same-origin', headers: (() => {
    const t = (() => { try { return localStorage.getItem('gb_token'); } catch { return null; } })();
    return t ? { Authorization: `Bearer ${t}` } : undefined;
  })() });
  if (!r.ok) throw new Error(await r.text());
  const name = /filename="([^"]+)"/.exec(r.headers.get('content-disposition') ?? '')?.[1] ?? fallback;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(await r.blob()); a.download = name; a.click();
  const href = a.href; setTimeout(() => URL.revokeObjectURL(href), 1000);   // revoking immediately can cancel the download
}

export default function DataPage() {
  const { ws } = useParams<{ ws: string }>();
  const [cfg, setCfg] = useState<Config | null>(null);
  const [list, setList] = useState<Summary[]>([]);
  const [cur, setCur] = useState<Detail | null>(null);
  const [classes, setClasses] = useState<string[]>([]);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState('');
  const [origin, setOrigin] = useState<'database' | 'openmetadata'>('database');
  const [form, setForm] = useState({ name: '', connection: '', url: '', sql_schema: '', tables: '', om_url: '', om_token: '', om_database_schema: '' });
  const [open, setOpen] = useState<string | null>(null);

  const loadList = useCallback(async () => setList(await api<Summary[]>(`/workspaces/${ws}/structured`)), [ws]);
  const loadOnto = useCallback(async () => {
    const r = await api(`/workspaces/${ws}/ontology`);
    setClasses(r.ontology.classes.map((c: any) => c.name).sort());
  }, [ws]);

  useEffect(() => {
    api<Config>(`/workspaces/${ws}/structured/config`).then(setCfg).catch(() => {});
    loadList().catch((e) => toast(errMsg(e), 'err')); loadOnto().catch(() => {});
  }, [ws, loadList, loadOnto]);

  async function select(id: string) {
    if (dirty && !confirm('Discard unsaved mapping changes?')) return;
    try {
      setCur(await api<Detail>(`/workspaces/${ws}/structured/${id}`)); setDirty(false); setOpen(null);
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function run<T>(label: string, fn: () => Promise<T>): Promise<T | undefined> {
    setBusy(label);
    try { return await fn(); } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function connect(e: React.FormEvent) {
    e.preventDefault();
    const body: any = { name: form.name || 'mapping', origin, connection: form.connection, sql_schema: form.sql_schema || null,
      tables: form.tables ? form.tables.split(',').map((s) => s.trim()).filter(Boolean) : null };
    if (origin === 'database') body.url = form.url;
    else Object.assign(body, { om_url: form.om_url, om_token: form.om_token, om_database_schema: form.om_database_schema });
    const d = await run('connect', () => post<Detail>(`/workspaces/${ws}/structured/introspect`, body));
    if (d) {
      toast(`Read ${d.tables} tables — review the mapping below`);
      setForm((f) => ({ ...f, om_token: '', url: '' })); setCur(d); setDirty(false); await loadList();
    }
  }

  function edit(fn: (m: Mapping) => void) {
    if (!cur) return;
    const m: Mapping = structuredClone(cur.mapping); fn(m); setCur({ ...cur, mapping: m }); setDirty(true);
  }

  async function save() {
    if (!cur) return;
    const d = await run('save', () => put<Detail>(`/workspaces/${ws}/structured/${cur.id}/mapping`, { mapping: cur.mapping, connection: cur.connection }));
    if (d) { setCur(d); setDirty(false); toast('Mapping saved'); await loadList(); }
  }

  async function needSaved() { if (dirty) await save(); }

  async function suggest() {
    if (!cur) return; await needSaved();
    const d = await run('suggest', () => post<Detail>(`/workspaces/${ws}/structured/${cur.id}/suggest`));
    if (d) { setCur(d); toast('LLM suggestions applied to new tables — check them, then save'); }
  }

  async function applyOnto() {
    if (!cur) return; await needSaved();
    const r = await run('apply', () => post(`/workspaces/${ws}/structured/${cur.id}/apply-ontology`));
    if (r) {
      toast(r.version ? `Ontology v${r.version}: +${r.added.classes} classes, +${r.added.properties} properties, +${r.added.relations} relations` : 'Ontology already covers this mapping');
      await loadOnto(); notifyChanged();
    }
  }

  async function materialize() {
    if (!cur) return; await needSaved();
    const r = await run('load', () => post<{ job_id: string }>(`/workspaces/${ws}/structured/${cur.id}/materialize`));
    if (!r) return;
    setBusy('load');
    let finished = false, failures = 0;
    try {
      for (let i = 0; i < 600 && !finished; i++) {
        await new Promise((ok) => setTimeout(ok, 1000));
        let j: Job;
        try { j = await api<Job>(`/workspaces/${ws}/jobs/${r.job_id}`); failures = 0; }
        catch (e) { if (++failures >= 5) { toast(errMsg(e), 'err'); finished = true; } continue; }
        if (j.status === 'done') {
          toast(`Loaded ${j.result.nodes} nodes and ${j.result.edges} relations into the graph${j.result.errors.length ? ` (${j.result.errors.length} errors)` : ''}`, j.result.errors.length ? 'err' : 'ok');
          finished = true;
        } else if (j.status === 'failed') { toast(j.error.split('\n')[0], 'err'); finished = true; }
      }
      if (!finished) toast('Still loading in the background — check back later', 'info');
    } finally { setBusy(''); }
    await select(cur.id); loadList().catch(() => {}); notifyChanged();
  }

  const src = (t: TableMap) => cur?.snapshot.tables.find((s) => s.name === t.table);
  const f = (k: keyof typeof form) => ({ value: form[k], onChange: (e: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [k]: e.target.value }) });

  return (
    <div className="data-page">
      <div className="grid2 wide-left">
        <section className="card">
          <h3>🗄️ Structured data → ontology + R2RML</h3>
          <p className="muted small">Read a database schema directly or from <b>OpenMetadata</b> (glossary terms and PII tags included).
            OntologyBuilder proposes classes, properties and relations; you review; then download a W3C <b>R2RML</b> mapping (Ontop, Morph-KGC)
            and the ontology <b>TTL</b>, or load the rows into the graph next to your document facts.</p>
          <div className="toolbar">
            <button className={origin === 'database' ? '' : 'secondary'} onClick={() => setOrigin('database')} type="button">Database</button>
            <button className={origin === 'openmetadata' ? '' : 'secondary'} onClick={() => setOrigin('openmetadata')} type="button">OpenMetadata</button>
          </div>
          <form onSubmit={connect} className="form-grid">
            <label>Name<input placeholder="core-banking" {...f('name')} required /></label>
            <label>Connection {cfg?.sources.length ? '' : <span className="muted small">(none configured — set GB_SOURCES)</span>}
              <select value={form.connection} onChange={(e) => setForm({ ...form, connection: e.target.value })}>
                <option value="">{origin === 'database' ? '— use URL below —' : '— none (mapping only) —'}</option>
                {cfg?.sources.map((s) => <option key={s}>{s}</option>)}
              </select></label>
            {origin === 'database' ? (
              <label className="span2">Database URL <span className="muted small">(password-less, e.g. sqlite:///data/bank.db — a password here is used once and never stored)</span>
                <input placeholder="postgresql+psycopg://user@host/db" {...f('url')} /></label>
            ) : (<>
              <label>OpenMetadata URL<input placeholder={cfg?.openmetadata_url || 'http://openmetadata:8585'} {...f('om_url')} /></label>
              <label>Bot token <span className="muted small">{cfg?.openmetadata_token_set ? '(server token set)' : '(used once, not stored)'}</span>
                <input type="password" autoComplete="off" {...f('om_token')} /></label>
              <label className="span2">databaseSchema FQN<input placeholder="mysql_prod.bank.core" {...f('om_database_schema')} required /></label>
            </>)}
            <label>Schema <span className="muted small">(optional)</span><input placeholder="public" {...f('sql_schema')} /></label>
            <label>Tables <span className="muted small">(optional, comma-separated)</span><input placeholder="customers, accounts" {...f('tables')} /></label>
            <button disabled={!!busy} className="span2">{busy === 'connect' ? 'Reading schema…' : 'Read schema & propose mapping'}</button>
          </form>
        </section>
        <section className="card">
          <h3>Mappings</h3>
          {list.length === 0 && <p className="muted small">None yet.</p>}
          {list.map((p) => (
            <div key={p.id} className={`list-row ${cur?.id === p.id ? 'active' : ''}`} onClick={() => select(p.id)} style={{ cursor: 'pointer' }}
              role="button" tabIndex={0} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); select(p.id); } }}>
              <b>{p.name}</b> <span className="tag">{p.origin}</span>
              <div className="muted small">{p.included}/{p.tables} tables · {p.new_classes} new classes{p.last_run?.nodes != null ? ` · loaded ${p.last_run.nodes} rows` : ''}</div>
              <div className="muted small" style={{ wordBreak: 'break-all' }}>{p.location}</div>
            </div>
          ))}
        </section>
      </div>

      {cur && (
        <section className="card">
          <div className="toolbar">
            <h3 style={{ margin: 0 }}>{cur.name}</h3>
            <span className="muted small">{cur.location}</span>
            <div className="spacer" />
            <button className="secondary" onClick={suggest} disabled={!!busy} title="Let the LLM place tables that matched no existing class">{busy === 'suggest' ? 'Thinking…' : '🤖 Suggest classes'}</button>
            <button onClick={save} disabled={!dirty || !!busy}>{dirty ? 'Save mapping' : 'Saved'}</button>
          </div>
          <div className="toolbar">
            <button className="secondary" onClick={() => run('dl', () => download(`/workspaces/${ws}/structured/${cur.id}/r2rml.ttl`, 'r2rml.ttl'))}>⬇ R2RML mapping (.ttl)</button>
            <button className="secondary" onClick={() => run('dl', () => download(`/workspaces/${ws}/structured/${cur.id}/ontology.ttl`, 'ontology.ttl'))}>⬇ Ontology (.ttl)</button>
            <button className="secondary" disabled={!cur.connection} title={cur.connection ? '' : 'Needs a connection'} onClick={() => run('dl', () => download(`/workspaces/${ws}/structured/${cur.id}/data.nt`, 'data.nt'))}>⬇ Sample data (.nt)</button>
            <div className="spacer" />
            <button onClick={applyOnto} disabled={!!busy}>{busy === 'apply' ? 'Applying…' : '① Add to ontology'}</button>
            <button onClick={materialize} disabled={!!busy || !cur.connection} title={cur.connection ? '' : 'Choose a connection (GB_SOURCES) to load rows'}>{busy === 'load' ? 'Loading rows…' : '② Load rows into graph'}</button>
          </div>
          <div className="toolbar small">
            <label>Base IRI <input style={{ width: 340 }} value={cur.mapping.base_iri} onChange={(e) => edit((m) => { m.base_iri = e.target.value; })} /></label>
            <label>Connection <select value={cur.connection} onChange={(e) => { setCur({ ...cur, connection: e.target.value }); setDirty(true); }}>
              <option value="">—</option>
              {[...new Set([...(cfg?.sources ?? []), ...(cur.connection ? [cur.connection] : [])])].map((s) => <option key={s}>{s}</option>)}
            </select></label>
          </div>
          <datalist id="onto-classes">{classes.map((c) => <option key={c} value={c} />)}</datalist>

          {cur.mapping.tables.map((t, ti) => {
            const s = src(t);
            const cols = s?.columns.map((c) => c.name) ?? [];
            const isOpen = open === t.table;
            return (
              <div key={t.table} className={`map-table ${t.include ? '' : 'off'}`}>
                <div className="toolbar" style={{ marginBottom: 0 }}>
                  <input type="checkbox" aria-label={`Include table ${t.table}`} checked={t.include} onChange={(e) => edit((m) => { m.tables[ti].include = e.target.checked; })} title="Include table" />
                  <b style={{ minWidth: 160, cursor: 'pointer' }} onClick={() => setOpen(isOpen ? null : t.table)}>{isOpen ? '▾' : '▸'} {t.table}</b>
                  <span>→</span>
                  <input list="onto-classes" style={{ width: 200 }} value={t.class_name}
                    onChange={(e) => edit((m) => { m.tables[ti].class_name = e.target.value; m.tables[ti].new_class = !classes.includes(e.target.value); })} />
                  <span className={`pill ${t.new_class ? 'queued' : 'done'}`}>{MATCH[t.matched_by] ?? t.matched_by}{t.new_class && t.matched_by !== 'new' ? ' · new' : ''}</span>
                  {t.new_class && <label className="small">parent <select value={t.parent ?? ''} onChange={(e) => edit((m) => { m.tables[ti].parent = e.target.value || null; })}>
                    <option value="">—</option>{classes.map((c) => <option key={c}>{c}</option>)}</select></label>}
                  <label className="small">label <select value={t.label_column ?? ''} onChange={(e) => edit((m) => { m.tables[ti].label_column = e.target.value || null; })}>
                    <option value="">—</option>{cols.map((c) => <option key={c}>{c}</option>)}</select></label>
                  <span className="muted small">key: {t.subject_columns.join(', ') || <b style={{ color: 'var(--danger)' }}>none</b>}</span>
                  <span className="muted small">{t.columns.filter((c) => c.include).length} props · {t.relations.length} rel</span>
                  {s?.glossary.map((g) => <span key={g} className="tag">{g}</span>)}
                </div>
                {isOpen && (
                  <div className="map-detail">
                    {s?.description && <p className="muted small">{s.description}</p>}
                    <table className="tbl">
                      <thead><tr><th></th><th>Column</th><th>Type</th><th>Property</th><th>Datatype</th><th>Note</th></tr></thead>
                      <tbody>{t.columns.map((c, ci) => (
                        <tr key={c.column} className={c.include ? '' : 'muted'}>
                          <td><input type="checkbox" aria-label={`Include column ${c.column}`} checked={c.include} onChange={(e) => edit((m) => { m.tables[ti].columns[ci].include = e.target.checked; })} /></td>
                          <td>{c.column}{t.subject_columns.includes(c.column) && ' 🔑'}</td>
                          <td className="muted small">{s?.columns.find((x) => x.name === c.column)?.data_type}</td>
                          <td><input value={c.property} onChange={(e) => edit((m) => { m.tables[ti].columns[ci].property = e.target.value; })} /></td>
                          <td><select value={c.datatype} onChange={(e) => edit((m) => { m.tables[ti].columns[ci].datatype = e.target.value; })}>{DATATYPES.map((d) => <option key={d}>{d}</option>)}</select></td>
                          <td className="small">{c.reason.startsWith('excluded') ? <span style={{ color: 'var(--danger)' }}>🔒 {c.reason}</span> : <span className="muted">{c.reason}</span>}</td>
                        </tr>))}
                      </tbody>
                    </table>
                    {t.relations.length > 0 && (<>
                      <h4>Relations (foreign keys)</h4>
                      {t.relations.map((r, ri) => (
                        <div key={ri} className="toolbar small">
                          <input type="checkbox" aria-label={`Include relation ${r.relation}`} checked={r.include} onChange={(e) => edit((m) => { m.tables[ti].relations[ri].include = e.target.checked; })} />
                          <span>{t.class_name}</span>
                          <input style={{ width: 160 }} value={r.relation} onChange={(e) => edit((m) => { m.tables[ti].relations[ri].relation = e.target.value; })} />
                          <span>→ {cur.mapping.tables.find((x) => x.table.split('.').pop() === r.ref_table.split('.').pop())?.class_name ?? r.ref_table}</span>
                          <span className="muted">({r.columns.join(',')} = {r.ref_table}.{r.ref_columns.join(',')})</span>
                        </div>))}
                    </>)}
                  </div>
                )}
              </div>
            );
          })}
          {cur.last_run?.errors?.length > 0 && <div className="banner warn-banner">Last load errors: {cur.last_run.errors.join(' · ')}</div>}
        </section>
      )}
    </div>
  );
}
