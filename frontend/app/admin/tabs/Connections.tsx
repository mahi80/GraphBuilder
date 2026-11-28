'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, post, put } from '@/lib/api';
import { errMsg } from '@/lib/util';
import {
  ConfigResp, ConfigVersion, deepClone, download, FieldMap, fmt, SourceDef, SourcesFile, srcName, TestResult, when, Workspace,
} from '../types';
import { ErrorBox, Loading, Modal, Section, useConfirm } from '../ui';
import { gatedSave, withForce, type GateResult } from '../gate';

type Saved = { version: number; gate?: GateResult };

const FIELD_ROWS: [keyof FieldMap, string, string][] = [
  ['id', 'Chunk id', 'the unique key of each chunk'],
  ['text', 'Text', 'the chunk text'],
  ['parent', 'Parent / topic id', 'shared by all chunks of one page or topic'],
  ['url', 'Link (URL)', 'used for citations'],
  ['title', 'Title', 'page or topic title'],
  ['breadcrumb', 'Breadcrumb', 'one field, or several separated by commas (e.g. book_title, chapter_title, title)'],
  ['product', 'Product', 'optional: only if each document carries its own product'],
  ['version', 'Version', 'optional: only if each document carries its own version'],
];

const EMPTY_INDEX: SourceDef = { index: '', name: '', product: '', version: '', workspace: '', endpoint: '', filter: '',
  vector_field: '', semantic_config: '', enabled: true };

export function TestResultView({ r }: { r: TestResult }) {
  return (
    <div className={`preflight pf-${r.ok ? (r.warnings.length ? 'warn' : 'ok') : 'fail'}`}>
      <div className="pf-head">
        <b>{r.ok ? '✓ Connected' : '✗ Could not connect'}</b>
        <span className="muted small">{r.auth ? `as ${r.auth}` : ''}{r.count != null ? ` · ${fmt(r.count)} chunks` : ''}</span>
      </div>
      {r.error && <p className="err-small">{r.error}</p>}
      {r.hint && <p className="small"><b>What to do:</b> {r.hint}</p>}
      {r.warnings.length > 0 && <ul>{r.warnings.map((w) => <li key={w} className="pf-warn"><span className="pf-mark">!</span>{w}</li>)}</ul>}
      {(r.vector_fields.length > 0 || r.semantic_configs.length > 0) && (
        <p className="small">Vector fields: {r.vector_fields.join(', ') || '—'} · Semantic configurations: {r.semantic_configs.join(', ') || '—'}</p>)}
      {r.ok && r.fields.length === 0 && <p className="hint">The field list could not be read (the app identity may not be allowed to read the index definition), but searching works.</p>}
      {r.fields.length > 0 && (
        <details><summary className="small">{r.fields.length} fields in this index</summary>
          <table className="tbl"><thead><tr><th>Field</th><th>Type</th><th>Key</th><th>Readable</th><th>Filter</th><th>Sort</th><th>Search</th></tr></thead>
            <tbody>{r.fields.map((f) => (
              <tr key={f.name}><td className="mono">{f.name}</td><td className="small">{f.type}{f.dimensions ? ` (${f.dimensions} dims)` : ''}</td>
                <td>{f.key ? '✓' : ''}</td><td>{f.retrievable ? '✓' : ''}</td><td>{f.filterable ? '✓' : ''}</td>
                <td>{f.sortable ? '✓' : ''}</td><td>{f.searchable ? '✓' : ''}</td></tr>))}</tbody></table>
        </details>)}
    </div>
  );
}

export default function ConnectionsTab() {
  const [cfg, setCfg] = useState<ConfigResp | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState('');
  const [glob, setGlob] = useState<SourcesFile | null>(null);
  const [auth, setAuth] = useState<'mi' | 'key'>('mi');
  const [breadcrumb, setBreadcrumb] = useState('');
  const [note, setNote] = useState('');
  const [edit, setEdit] = useState<{ orig: string | null; def: SourceDef } | null>(null);
  const [tests, setTests] = useState<Record<string, TestResult>>({});
  const [versions, setVersions] = useState<ConfigVersion[] | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [yamlFile, setYamlFile] = useState<{ name: string; text: string } | null>(null);
  const [yamlNote, setYamlNote] = useState('');
  const fileRef = useRef<HTMLInputElement>(null);
  const { ask, dialog } = useConfirm();

  const loadVersions = useCallback(async () => {
    try { setVersions(await api<ConfigVersion[]>('/admin/rag/config/versions')); } catch (e) { toast(errMsg(e), 'err'); setVersions([]); }
  }, []);
  const load = useCallback(async () => {
    try {
      const r = await api<ConfigResp>('/admin/rag/config');
      setCfg(r); setErr('');
      const c = deepClone(r.config);
      c.fields = { ...{ id: '', text: '', parent: '', url: '', title: '', breadcrumb: '', product: '', version: '' }, ...(c.fields ?? {}) };
      setGlob(c);
      setAuth(c.api_key_env ? 'key' : 'mi');
      setBreadcrumb(Array.isArray(c.fields.breadcrumb) ? c.fields.breadcrumb.join(', ') : c.fields.breadcrumb ?? '');
    } catch (e) { setErr(errMsg(e)); }
    loadVersions();
  }, [loadVersions]);
  useEffect(() => {
    load();
    api<Workspace[]>('/workspaces').then(setWorkspaces).catch(() => {});
  }, [load]);

  const indexes = cfg?.config.indexes ?? [];

  async function saveGlobal(e: React.FormEvent) {
    e.preventDefault();
    if (!glob || !cfg || busy) return;
    const parts = breadcrumb.split(',').map((s) => s.trim()).filter(Boolean);
    const config: SourcesFile = {
      ...cfg.config,                                 // keep everything this form does not edit (indexes, mapping, ...)
      endpoint: glob.endpoint.trim(),
      api_key_env: auth === 'key' ? glob.api_key_env.trim() : '',
      fields: { ...glob.fields, breadcrumb: parts.length > 1 ? parts : parts[0] ?? '' },
      order_by: glob.order_by?.trim() || null,
    };
    if (auth === 'key' && !config.api_key_env) { toast('Enter the name of the environment variable that holds the key', 'err'); return; }
    setBusy('global');
    try {
      await gatedSave((force) => put<Saved>(withForce('/admin/rag/config', force), { config, note: note.trim() || 'connection settings' }),
        ask, async (r) => { toast(`Saved as version ${r.version}`); setNote(''); await load(); });
    } catch (e2) { toast(errMsg(e2), 'err'); } finally { setBusy(''); }
  }

  async function saveIndex(e: React.FormEvent) {
    e.preventDefault();
    if (!edit || busy) return;
    const d = { ...edit.def, index: edit.def.index.trim(), name: edit.def.name.trim(), workspace: edit.def.workspace.trim() };
    if (!d.index) { toast('Enter the index (or alias) name', 'err'); return; }
    const key = srcName(d);
    if (!edit.orig && indexes.some((x) => srcName(x) === key)) { toast(`An index called "${key}" already exists: edit it instead`, 'err'); return; }
    setBusy('index');
    try {
      const orig = edit.orig;
      await gatedSave((force) => put<Saved>(withForce(`/admin/rag/indexes/${encodeURIComponent(key)}`, force), d), ask, async (r) => {
        if (orig && orig !== key) {                          // renamed: PUT adds the new name, so remove the old entry
          await api(withForce(`/admin/rag/indexes/${encodeURIComponent(orig)}`, true), { method: 'DELETE' });
        }
        toast(`${key} saved (version ${r.version})`); setEdit(null); await load();
      });
    } catch (e2) { toast(errMsg(e2), 'err'); } finally { setBusy(''); }
  }

  function remove(x: SourceDef) {
    const key = srcName(x);
    ask(<>Remove <b>{key}</b> from the catalog? Chunks already imported stay in the graph; nothing is deleted in Azure.
      You can bring it back from the version history.</>, async () => {
      try {
        await gatedSave((force) => api<Saved>(withForce(`/admin/rag/indexes/${encodeURIComponent(key)}`, force), { method: 'DELETE' }),
          ask, async (r) => { toast(`${key} removed (version ${r.version})`); await load(); });
      } catch (e) { toast(errMsg(e), 'err'); }
    }, { yes: 'Remove', danger: true });
  }

  async function test(x: SourceDef) {
    const key = srcName(x);
    setBusy(`test:${key}`);
    try {
      const r = await post<TestResult>('/admin/rag/test-connection', { source: key });
      setTests((m) => ({ ...m, [key]: r }));
      toast(r.ok ? `${key}: connected` : `${key}: ${r.error || 'connection failed'}`, r.ok ? 'ok' : 'err');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  function restore(v: ConfigVersion) {
    ask(<>Bring back version <b>{v.version}</b>{v.note ? <> (&ldquo;{v.note}&rdquo;)</> : ''}? It is saved as a new version, so nothing is lost.</>,
      async () => {
        try {
          await gatedSave((force) => post<Saved>(withForce('/admin/rag/config/restore', force), { version: v.version }), ask,
            async (r) => { toast(`Restored as version ${r.version}`); await load(); });
        }
        catch (e) { toast(errMsg(e), 'err'); }
      }, { yes: 'Restore' });
  }

  async function downloadYaml() {
    setBusy('yaml-get');
    try {
      const text = await api<string>('/admin/rag/config/yaml');
      download(`rag-sources-v${cfg?.version ?? 'current'}.yaml`, typeof text === 'string' ? text : JSON.stringify(text, null, 2), 'text/yaml');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function pickYaml(f: File | undefined) {
    if (!f) return;
    try { setYamlFile({ name: f.name, text: await f.text() }); } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function uploadYaml() {
    if (!yamlFile || busy) return;
    setBusy('yaml-post');
    try {
      const f = yamlFile;
      await gatedSave((force) => post<Saved>(withForce('/admin/rag/config/yaml', force), { yaml: f.text, note: yamlNote.trim() || `uploaded ${f.name}` }),
        ask, async (r) => {
          toast(`Catalog replaced from ${f.name} (version ${r.version})`);
          setYamlFile(null); setYamlNote(''); if (fileRef.current) fileRef.current.value = '';
          await load();
        });
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!cfg || !glob) return <Loading what="Loading the index catalog" />;

  const setF = (k: keyof FieldMap, v: string) => setGlob({ ...glob, fields: { ...glob.fields, [k]: v } });
  const setD = (patch: Partial<SourceDef>) => edit && setEdit({ ...edit, def: { ...edit.def, ...patch } });

  return (
    <div>
      <p className="muted small page-intro">The catalog lists every Azure AI Search index the app reads from. Changes are saved as numbered
        versions{cfg.version ? <> (now <b>version {cfg.version}</b>{cfg.updated_by ? `, by ${cfg.updated_by}` : ''}{cfg.updated_at ? ` on ${when(cfg.updated_at)}` : ''})</> : ''},
        so you can always go back. {cfg.source === 'file' && 'It is currently read from a file; your first save moves it into the database.'}
        {cfg.source === 'none' && 'Nothing is configured yet: start with the search service below.'}</p>

      <Section title="Indexes" help="One row per search index (or alias). Each index feeds one graph (workspace), usually one per product line."
        right={<button onClick={() => setEdit({ orig: null, def: { ...EMPTY_INDEX } })} disabled={!!busy}>+ Add index</button>}>
        {indexes.length === 0 ? <p className="empty">No indexes yet. Press &ldquo;Add index&rdquo; to connect your first one.</p> : (
          <table className="tbl">
            <thead><tr><th>Name</th><th>Index / alias</th><th>Product</th><th>Version</th><th>Graph (workspace)</th><th>Enabled</th><th /></tr></thead>
            <tbody>
              {indexes.map((x) => {
                const key = srcName(x);
                const t = tests[key];
                return [
                  <tr key={key}>
                    <td><b>{key}</b></td><td className="mono">{x.index || String(x.opensearch_index || x.jsonl || '')}</td>
                    <td>{x.product}</td><td>{x.version}</td><td>{x.workspace || <span className="muted">from name</span>}</td>
                    <td>{x.enabled === false ? <span className="pill">off</span> : <span className="pill done">on</span>}</td>
                    <td className="row-actions">
                      <button className="secondary small-btn" disabled={!!busy || !(x.index || x.jsonl)} onClick={() => test(x)}
                        title={x.index || x.jsonl ? 'Read the index definition and count its chunks' : 'Only Azure AI Search indexes and JSONL exports can be tested here'}>
                        {busy === `test:${key}` ? 'Testing…' : t ? (t.ok ? '✓ Test again' : '✗ Test again') : 'Test connection'}</button>{' '}
                      <button className="ghost small-btn" disabled={!!busy} onClick={() => setEdit({ orig: key, def: { ...EMPTY_INDEX, ...deepClone(x) } })}>Edit</button>{' '}
                      <button className="ghost small-btn" disabled={!!busy} onClick={() => remove(x)} aria-label={`Delete ${key}`}>Delete</button>
                    </td>
                  </tr>,
                  t && (
                    <tr key={`${key}-t`}><td colSpan={7}>
                      <TestResultView r={t} />
                      <button className="ghost small-btn" onClick={() => setTests((m) => { const c = { ...m }; delete c[key]; return c; })}>Hide result</button>
                    </td></tr>),
                ];
              })}
            </tbody>
          </table>)}
      </Section>

      <form className="card" onSubmit={saveGlobal}>
        <h3>Search service &amp; field names</h3>
        <p className="hint" style={{ marginTop: 0 }}>These apply to every index unless an index overrides them. Field names must match the names in your indexes exactly.</p>
        <div className="form-grid">
          <label className="span2">Search service address
            <input value={glob.endpoint} placeholder="https://<your-service>.search.windows.net" onChange={(e) => setGlob({ ...glob, endpoint: e.target.value })} />
          </label>
          <fieldset className="span2" style={{ border: '1px solid var(--line)', borderRadius: 8 }}>
            <legend className="small">How the app signs in to the search service</legend>
            <label className="check"><input type="radio" name="auth" checked={auth === 'mi'} onChange={() => setAuth('mi')} /> Managed identity (recommended: no key to manage;
              give the app identity <i>Search Index Data Reader</i>)</label>
            <label className="check"><input type="radio" name="auth" checked={auth === 'key'} onChange={() => setAuth('key')} /> API key, stored in an environment variable / Key Vault</label>
            {auth === 'key' && (
              <label className="small" style={{ display: 'block', marginTop: 6 }}>Name of the environment variable (not the key itself)
                <input style={{ width: '100%', marginLeft: 0 }} value={glob.api_key_env} placeholder="GB_AZURE_SEARCH_KEY"
                  onChange={(e) => setGlob({ ...glob, api_key_env: e.target.value })} /></label>)}
          </fieldset>
          {FIELD_ROWS.map(([k, label, help]) => (
            <label key={k}>{label} field
              {k === 'breadcrumb'
                ? <input value={breadcrumb} onChange={(e) => setBreadcrumb(e.target.value)} />
                : <input value={String(glob.fields[k] ?? '')} onChange={(e) => setF(k, e.target.value)} />}
              <span className="hint">{help}</span>
            </label>))}
          <label>Sort field (order_by)
            <input value={glob.order_by ?? ''} placeholder="chunk_id" onChange={(e) => setGlob({ ...glob, order_by: e.target.value })} />
            <span className="hint">a sortable field; needed for indexes over 100,000 chunks</span>
          </label>
          <label>What changed? (kept in the history)
            <input value={note} placeholder="e.g. switched to managed identity" onChange={(e) => setNote(e.target.value)} />
          </label>
        </div>
        <div className="row"><div className="spacer" /><button type="button" className="ghost" disabled={!!busy} onClick={load}>Discard changes</button>
          <button type="submit" disabled={!!busy}>{busy === 'global' ? 'Saving…' : 'Save settings'}</button></div>
      </form>

      <div className="grid2">
        <Section title="Version history" help="Every save creates a version. Restoring copies an old version into a new one."
          right={<button className="ghost small-btn" onClick={loadVersions} disabled={!!busy}>Refresh</button>}>
          {!versions ? <Loading /> : versions.length === 0 ? <p className="muted small">No saved versions yet.</p> : (
            <table className="tbl">
              <thead><tr><th>Version</th><th>When</th><th>By</th><th>Note</th><th>Indexes</th><th /></tr></thead>
              <tbody>{versions.map((v) => (
                <tr key={v.version}>
                  <td><b>{v.version}</b>{v.version === cfg.version && <span className="tag">current</span>}</td>
                  <td className="small">{when(v.created_at)}</td><td className="small">{v.created_by}</td><td className="small">{v.note}</td>
                  <td className="small">{Array.isArray(v.indexes) ? v.indexes.length : v.indexes}</td>
                  <td>{v.version !== cfg.version && <button className="ghost small-btn" disabled={!!busy} onClick={() => restore(v)}>Restore</button>}</td>
                </tr>))}</tbody>
            </table>)}
        </Section>
        <Section title="Backup as a file (YAML)" help="Download the whole catalog as a file, or replace it by uploading one. Never put keys or passwords in the file.">
          <div className="row"><button className="secondary" disabled={!!busy} onClick={downloadYaml}>{busy === 'yaml-get' ? 'Preparing…' : 'Download YAML'}</button></div>
          <label className="drop">
            <span className="drop-icon">⇪</span>{yamlFile ? <>Selected <b>{yamlFile.name}</b></> : 'Choose a .yaml file to upload'}
            <input ref={fileRef} type="file" accept=".yaml,.yml,text/yaml" aria-label="YAML file to upload" onChange={(e) => pickYaml(e.target.files?.[0])} />
          </label>
          {yamlFile && (
            <>
              <input aria-label="Note for this upload" placeholder="What changed? (optional)" value={yamlNote} onChange={(e) => setYamlNote(e.target.value)} />
              <div className="row"><span className="hint">Replaces the whole catalog. The current version stays in the history.</span><div className="spacer" />
                <button className="ghost" disabled={!!busy} onClick={() => { setYamlFile(null); if (fileRef.current) fileRef.current.value = ''; }}>Cancel</button>
                <button disabled={!!busy} onClick={uploadYaml}>{busy === 'yaml-post' ? 'Uploading…' : 'Upload & replace'}</button></div>
            </>)}
        </Section>
      </div>

      {edit && (
        <Modal title={edit.orig ? `Edit ${edit.orig}` : 'Add an index'} onClose={() => !busy && setEdit(null)}>
          <form onSubmit={saveIndex}>
            <div className="form-grid">
              <label>Index or alias name *
                <input required value={edit.def.index} placeholder="techdocs-alm-2612" onChange={(e) => setD({ index: e.target.value })} />
                <span className="hint">as shown in the Azure portal; an alias survives index rebuilds</span></label>
              <label>Display name
                <input value={edit.def.name} placeholder={edit.def.index || 'same as index'} onChange={(e) => setD({ name: e.target.value })} />
                <span className="hint">optional; defaults to the index name</span></label>
              <label>Product<input value={edit.def.product} placeholder="ALM" onChange={(e) => setD({ product: e.target.value })} /></label>
              <label>Version<input value={edit.def.version} placeholder="2612" onChange={(e) => setD({ version: e.target.value })} /></label>
              <label>Graph (workspace)
                <input list="adm-ws" value={edit.def.workspace} placeholder="alm" onChange={(e) => setD({ workspace: e.target.value.toLowerCase() })} />
                <datalist id="adm-ws">{workspaces.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}</datalist>
                <span className="hint">all versions of one product usually share one graph</span></label>
              <label>Vector field<input value={edit.def.vector_field} placeholder="embedding" onChange={(e) => setD({ vector_field: e.target.value })} />
                <span className="hint">optional; reuses the index&apos;s own vectors</span></label>
              <label>Semantic configuration<input value={edit.def.semantic_config} placeholder="default" onChange={(e) => setD({ semantic_config: e.target.value })} /></label>
              <label>Filter (optional)<input value={edit.def.filter} placeholder="lang eq 'en'" onChange={(e) => setD({ filter: e.target.value })} />
                <span className="hint">only import chunks that match</span></label>
              <label className="span2">Different search service (optional)
                <input value={edit.def.endpoint} placeholder="leave empty to use the shared service" onChange={(e) => setD({ endpoint: e.target.value })} /></label>
              <label className="span2" style={{ flexDirection: 'row', alignItems: 'center' }}>
                <input type="checkbox" checked={edit.def.enabled !== false} onChange={(e) => setD({ enabled: e.target.checked })} /> Enabled (included in &ldquo;Sync everything&rdquo; and the nightly run)</label>
            </div>
            <div className="row"><div className="spacer" />
              <button type="button" className="ghost" disabled={!!busy} onClick={() => setEdit(null)}>Cancel</button>
              <button type="submit" disabled={!!busy}>{busy === 'index' ? 'Saving…' : 'Save index'}</button></div>
          </form>
        </Modal>)}
      {dialog}
    </div>
  );
}
