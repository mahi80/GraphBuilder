'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import OntologyLibrary from '@/components/OntologyLibrary';
import { toast } from '@/components/Toast';
import { api, Job, Ontology, post, put, VIEW_COLORS } from '@/lib/api';
import { errMsg } from '@/lib/util';

type OkfScope = { product: string; version: string; chunks: number };
type OkfSummary = { entities: number; relations: number; classes: number; pages: number; truncated: boolean;
  by_class: Record<string, number>; scopes: OkfScope[] };

type Version = { version: number; note: string; created_by: string; created_at: string; classes: number; relations: number };
type ImportResult = { dry_run: boolean; version?: number; report: any; sample_classes?: any[]; sample_relations?: any[] };

export default function OntologyPage() {
  const { ws } = useParams<{ ws: string }>();
  const [onto, setOnto] = useState<Ontology | null>(null);
  const [version, setVersion] = useState(0);
  const [versions, setVersions] = useState<Version[]>([]);
  const [seeds, setSeeds] = useState<string[]>([]);
  const [json, setJson] = useState('');
  const [mode, setMode] = useState<'view' | 'json' | 'import' | 'library'>('view');
  const [filter, setFilter] = useState('');
  const [msg, setMsg] = useState('');
  const [proposal, setProposal] = useState<{ job: Job; pick: Set<string> } | null>(null);
  const [okfScope, setOkfScope] = useState('');            // '' = everything, 'P|' = all versions of P, 'P|V'
  const [okfSum, setOkfSum] = useState<OkfSummary | null>(null);
  const okfQuery = useMemo(() => {
    const [product = '', version = ''] = okfScope.split('|');
    return new URLSearchParams(Object.entries({ product, version }).filter(([, v]) => v)).toString();
  }, [okfScope]);
  useEffect(() => {
    let live = true;
    setOkfSum(null);
    api<OkfSummary>(`/workspaces/${ws}/export/okf/summary${okfQuery ? '?' + okfQuery : ''}`)
      .then((r) => { if (live) setOkfSum(r); }).catch(() => {});
    return () => { live = false; };
  }, [ws, okfQuery, version]);
  const okfProducts = useMemo(() => {
    const m = new Map<string, OkfScope[]>();
    (okfSum?.scopes ?? []).forEach((s) => m.set(s.product, [...(m.get(s.product) ?? []), s]));
    return [...m.entries()];
  }, [okfSum?.scopes]);
  // import form
  const [files, setFiles] = useState<FileList | null>(null);
  const [impMode, setImpMode] = useState<'merge' | 'replace'>('merge');
  const [nsFilter, setNsFilter] = useState('');
  const [maxClasses, setMaxClasses] = useState(5000);
  const [preview, setPreview] = useState<ImportResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [learning, setLearning] = useState(false);
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  const load = useCallback(async () => {
    const [o, v, s] = await Promise.all([
      api(`/workspaces/${ws}/ontology`), api<Version[]>(`/workspaces/${ws}/ontology/versions`), api<string[]>('/seeds'),
    ]);
    setOnto(o.ontology); setVersion(o.version); setVersions(v); setSeeds(s);
    setJson(JSON.stringify(o.ontology, null, 2));
  }, [ws]);
  useEffect(() => { load().catch((e) => setMsg(errMsg(e))); }, [load]);

  async function saveJson() {
    try {
      const r = await put(`/workspaces/${ws}/ontology`, { ontology: JSON.parse(json), note: 'edited in UI' });
      setMsg(`Saved version ${r.version}`); setMode('view'); await load();
    } catch (e) { setMsg(errMsg(e)); }
  }

  async function mergeSeed(name: string) {
    try {
      const r = await post(`/workspaces/${ws}/ontology/seed/${name}`);
      setMsg(`Merged seed → v${r.version}`); await load();
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function runImport(dry: boolean) {
    if (!files?.length) { setMsg('Choose one or more ontology files'); return; }
    setBusy(true); setMsg('');
    try {
      const fd = new FormData();
      Array.from(files).forEach((f) => fd.append('files', f));
      fd.append('mode', impMode);
      fd.append('include_namespaces', nsFilter);
      fd.append('max_classes', String(maxClasses));
      fd.append('dry_run', String(dry));
      const r = await api<ImportResult>(`/workspaces/${ws}/ontology/import`, { method: 'POST', body: fd });
      if (dry) setPreview(r);
      else { setMsg(`Imported → v${r.version}`); setPreview(null); setMode('view'); await load(); }
    } catch (e) { setMsg(errMsg(e)); } finally { setBusy(false); }
  }

  async function propose() {
    if (learning) return;
    setLearning(true);
    let job_id: string;
    try {
      ({ job_id } = await post(`/workspaces/${ws}/ontology/propose`, {}));
    } catch (e) { toast(errMsg(e), 'err'); setLearning(false); return; }
    setMsg('Learning schema from documents…');
    let failures = 0;
    const poll = async () => {
      if (!alive.current) return;                     // page unmounted: stop polling
      try {
        const j = await api<Job>(`/workspaces/${ws}/jobs/${job_id}`);
        if (!alive.current) return;
        failures = 0;
        if (j.status === 'done') {
          const pick = new Set<string>([...j.result.proposal.classes.map((c: any) => 'c:' + c.name), ...j.result.proposal.relations.map((r: any) => 'r:' + r.name)]);
          setProposal({ job: j, pick }); setMsg(''); setLearning(false);
          return;
        }
        if (j.status === 'failed') { setMsg(j.error); setLearning(false); return; }
      } catch (e) {
        if (!alive.current) return;
        if (++failures >= 5) { setMsg(errMsg(e)); toast(errMsg(e), 'err'); setLearning(false); return; }
      }
      setTimeout(poll, 1500 * 2 ** failures);
    };
    poll();
  }

  async function applyProposal() {
    if (!proposal) return;
    const classes = [...proposal.pick].filter((x) => x.startsWith('c:')).map((x) => x.slice(2));
    const relations = [...proposal.pick].filter((x) => x.startsWith('r:')).map((x) => x.slice(2));
    try {
      const r = await post(`/workspaces/${ws}/ontology/apply-proposal`, { job_id: proposal.job.id, classes, relations });
      setMsg(`Applied → v${r.version}`); setProposal(null); await load();
    } catch (e) { setMsg(errMsg(e)); }
  }

  const classes = useMemo(() => {
    const f = filter.toLowerCase();
    return (onto?.classes ?? []).filter((c) => !f || c.name.toLowerCase().includes(f) || c.label?.toLowerCase().includes(f) || (c.aliases ?? []).some((a) => a.toLowerCase().includes(f)));
  }, [onto, filter]);
  const relations = useMemo(() => {
    const f = filter.toLowerCase();
    return (onto?.relations ?? []).filter((r) => !f || [r.name, r.domain, r.range].some((x) => x.toLowerCase().includes(f)));
  }, [onto, filter]);
  const togglePick = (k: string) => setProposal((p) => {
    if (!p) return p;
    const n = new Set(p.pick); n.has(k) ? n.delete(k) : n.add(k); return { ...p, pick: n };
  });

  return (
    <div className="grid2 wide-left">
      <section className="card">
        <div className="toolbar">
          <b>Ontology v{version}</b>
          <span className="muted">{onto?.classes.length ?? 0} classes · {onto?.relations.length ?? 0} relations</span>
          <input aria-label="Filter classes and relations" placeholder="filter…" value={filter} onChange={(e) => setFilter(e.target.value)} />
          <div className="spacer" />
          <button className={mode === 'view' ? '' : 'ghost'} onClick={() => setMode('view')}>View</button>
          <button className={mode === 'library' ? '' : 'ghost'} onClick={() => setMode('library')}>📚 Library</button>
          <button className={mode === 'import' ? '' : 'ghost'} onClick={() => setMode('import')}>Import file</button>
          <button className={mode === 'json' ? '' : 'ghost'} onClick={() => setMode('json')}>Edit JSON</button>
        </div>
        {msg && <p className="muted">{msg}</p>}

        {mode === 'view' && (
          <div className="onto-cols">
            <div>
              <h4>Classes</h4>
              <ul className="onto-list">
                {classes.slice(0, 500).map((c) => (
                  <li key={c.name} title={c.iri ?? ''}>
                    <b>{c.name}</b>{c.parent && <span className="muted"> ⊂ {c.parent}</span>}
                    {c.label && c.label.toLowerCase().replace(/\s/g, '') !== c.name.toLowerCase() && <span className="muted"> “{c.label}”</span>}
                    {(c.aliases?.length ?? 0) > 0 && <span className="muted"> also: {c.aliases!.join(', ')}</span>}
                    {c.properties.length > 0 && <div className="props">{c.properties.map((p) => `${p.name}:${p.datatype}${p.required ? '!' : ''}`).join(', ')}</div>}
                    {c.description && <div className="desc">{c.description}</div>}
                  </li>
                ))}
                {classes.length > 500 && <li className="muted">…{classes.length - 500} more (use filter)</li>}
              </ul>
            </div>
            <div>
              <h4>Relations</h4>
              <ul className="onto-list">
                {relations.slice(0, 500).map((r) => (
                  <li key={r.name} title={r.iri ?? ''}>
                    {r.domain} <b style={{ color: VIEW_COLORS[r.view] }}>—{r.name}→</b> {r.range}
                    <span className="tag">{r.view}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        )}

        {mode === 'import' && (
          <div className="import">
            <p className="hint">
              Upload FIBO modules, schema.org, or your own OWL model — Turtle (.ttl), RDF/XML (.owl, .rdf), JSON-LD, N-Triples,
              or OntologyBuilder JSON. Select several files to import FIBO modules together. Original IRIs are preserved in exports.
            </p>
            <label className="drop">
              <input type="file" multiple accept=".ttl,.owl,.rdf,.xml,.jsonld,.json,.nt,.n3" onChange={(e) => { setFiles(e.target.files); setPreview(null); }} />
              <span>{files?.length ? Array.from(files).map((f) => f.name).join(', ') : 'Choose ontology file(s)'}</span>
            </label>
            <div className="row">
              <label>Mode <select value={impMode} onChange={(e) => setImpMode(e.target.value as any)}>
                <option value="merge">merge into current</option><option value="replace">replace current</option>
              </select></label>
              <label>Max classes <input type="number" value={maxClasses} onChange={(e) => setMaxClasses(+e.target.value)} /></label>
            </div>
            <input placeholder="Only keep IRIs starting with… (comma-separated, optional — e.g. https://spec.edmcouncil.org/fibo/ontology/FBC/)"
              value={nsFilter} onChange={(e) => setNsFilter(e.target.value)} />
            <div className="row">
              <button className="ghost" disabled={busy} onClick={() => runImport(true)}>Preview</button>
              <button disabled={busy || !preview} onClick={() => runImport(false)}>Import</button>
            </div>
            {preview && (
              <div className="preview">
                <p>
                  <b>{preview.report.classes}</b> classes · <b>{preview.report.relations}</b> relations ·{' '}
                  <b>{preview.report.datatype_properties}</b> properties · {preview.report.generic_relations} generic relations →
                  result {preview.report.resulting_classes} classes / {preview.report.resulting_relations} relations
                </p>
                {Object.keys(preview.report.skipped).length > 0 && <p className="muted">Skipped: {Object.entries(preview.report.skipped).map(([k, v]) => `${k} (${v})`).join(', ')}</p>}
                {preview.report.warnings.map((w: string) => <p key={w} className="warn">{w}</p>)}
                <p className="muted">Namespaces: {Object.entries(preview.report.namespaces).map(([k, v]) => `${k} (${v})`).join(' · ')}</p>
                <p className="muted">Sample: {preview.sample_classes?.map((c) => c.name).join(', ')}</p>
              </div>
            )}
          </div>
        )}

        {mode === 'library' && <OntologyLibrary ws={ws} onImported={() => { load(); setMode('view'); }} />}

        {mode === 'json' && (
          <>
            <textarea className="mono" rows={30} value={json} onChange={(e) => setJson(e.target.value)} />
            <button onClick={saveJson}>Save as new version</button>
          </>
        )}
      </section>

      <section className="card">
        <h3>Build</h3>
        <div className="row wrap">
          {seeds.map((s) => <button key={s} className="ghost" onClick={() => mergeSeed(s)}>Merge seed: {s}</button>)}
          <button className="ghost" onClick={propose} disabled={learning}>{learning ? 'Learning…' : '✨ Learn from documents'}</button>
        </div>
        {proposal && (
          <div className="proposal">
            <h4>Proposed additions</h4>
            <p className="muted">{proposal.job.result.proposal.rationale}</p>
            {proposal.job.result.proposal.classes.map((c: any) => (
              <label key={c.name} className="check"><input type="checkbox" checked={proposal.pick.has('c:' + c.name)} onChange={() => togglePick('c:' + c.name)} />
                class <b>{c.name}</b>{c.parent ? ` ⊂ ${c.parent}` : ''}{c.aliases?.length ? ` (also: ${c.aliases.join(', ')})` : ''}</label>
            ))}
            {proposal.job.result.proposal.relations.map((r: any) => (
              <label key={r.name} className="check"><input type="checkbox" checked={proposal.pick.has('r:' + r.name)} onChange={() => togglePick('r:' + r.name)} />
                {r.domain} —<b>{r.name}</b>→ {r.range}</label>
            ))}
            {proposal.job.result.warnings.map((w: string) => <p key={w} className="warn">{w}</p>)}
            <button onClick={applyProposal}>Apply selected</button>
          </div>
        )}
        <h3>Export</h3>
        <div className="row wrap">
          <a className="button ghost" href={`/api/workspaces/${ws}/ontology/export?format=owl`} target="_blank">OWL (Turtle)</a>
          <a className="button ghost" href={`/api/workspaces/${ws}/ontology/export?format=shacl`} target="_blank">SHACL shapes</a>
          <a className="button ghost" href={`/api/workspaces/${ws}/graph/export?format=ttl`} target="_blank">Graph as RDF</a>
        </div>
        <div className="okf card-inner">
          <div className="row wrap">
            <b title="Open Knowledge Format v0.2: one Markdown page per class, relation and entity, with typed relations and links back to the source chunks">OKF bundle</b>
            <select aria-label="OKF scope" value={okfScope} onChange={(e) => setOkfScope(e.target.value)}>
              <option value="">All products &amp; versions</option>
              {okfProducts.map(([prod, vs]) => (
                <optgroup key={prod} label={prod || '(no product)'}>
                  {vs.length > 1 && <option value={`${prod}|`}>{prod} — all versions</option>}
                  {vs.map((s) => <option key={s.version} value={`${s.product}|${s.version}`}>{s.product} {s.version} · {s.chunks.toLocaleString()} chunks</option>)}
                </optgroup>
              ))}
            </select>
            <a className={`button ${okfSum && okfSum.entities === 0 ? 'ghost disabled' : ''}`}
               aria-disabled={okfSum?.entities === 0}
               href={`/api/workspaces/${ws}/export/okf${okfQuery ? '?' + okfQuery : ''}`}
               onClick={(e) => { if (okfSum?.entities === 0) e.preventDefault(); }}>Download .zip</a>
          </div>
          {!okfSum && <p className="muted">Counting…</p>}
          {okfSum && okfSum.entities > 0 && (
            <p className="muted">
              {okfSum.entities.toLocaleString()} entities · {okfSum.relations.toLocaleString()} relations · {okfSum.classes} classes · <b>{okfSum.pages.toLocaleString()} pages</b>
              {Object.keys(okfSum.by_class).length > 0 && <> — {Object.entries(okfSum.by_class).slice(0, 4).map(([c, n]) => `${c} ${n}`).join(', ')}{Object.keys(okfSum.by_class).length > 4 ? ', …' : ''}</>}
            </p>
          )}
          {okfSum && okfSum.entities === 0 && <p className="warn">No reviewed facts {okfScope ? 'in this scope' : 'yet'} — approve candidates on the Review tab first.</p>}
          {okfSum?.truncated && <p className="warn">Graph is larger than the export limit; use the CLI with --limit for the full bundle.</p>}
        </div>
        <h3>Versions</h3>
        <table>
          <tbody>
            {versions.map((v) => (
              <tr key={v.version}><td>v{v.version}</td><td>{v.classes}c / {v.relations}r</td><td className="muted">{v.note}</td><td className="muted">{v.created_by}</td></tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}
