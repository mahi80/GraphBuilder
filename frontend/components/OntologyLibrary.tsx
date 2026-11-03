'use client';

import { useEffect, useMemo, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, notifyChanged, post } from '@/lib/api';
import { errMsg } from '@/lib/util';

type Pack = { id: string; name: string; domain: string; publisher: string; license: string; homepage: string; description: string };
type Preview = { report: any; sample_classes: string[]; sample_relations: string[] };

const ICON: Record<string, string> = { Finance: '🏦', Manufacturing: '🏭', Pharma: '💊', 'IoT / Manufacturing': '📡', 'Retail / Supply chain': '📦', General: '🌐' };

export default function OntologyLibrary({ ws, onImported }: { ws: string; onImported: () => void }) {
  const [packs, setPacks] = useState<Pack[]>([]);
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [preview, setPreview] = useState<Record<string, Preview>>({});
  const [mode, setMode] = useState<'merge' | 'replace'>('merge');

  useEffect(() => { api<Pack[]>('/ontology/library').then(setPacks).catch((e) => toast(errMsg(e), 'err')); }, []);

  const domains = useMemo(() => {
    const f = filter.toLowerCase();
    const by: Record<string, Pack[]> = {};
    packs.filter((p) => !f || `${p.name} ${p.domain} ${p.description}`.toLowerCase().includes(f))
      .forEach((p) => { (by[p.domain] ??= []).push(p); });
    return Object.entries(by);
  }, [packs, filter]);

  async function run(p: Pack, dry: boolean) {
    setBusy(p.id + (dry ? ':dry' : ''));
    try {
      const r = await post(`/workspaces/${ws}/ontology/library/${p.id}`, { mode, dry_run: dry });
      if (dry) setPreview((x) => ({ ...x, [p.id]: r }));
      else {
        toast(`${p.name} imported → ontology v${r.version} (${r.report.resulting_classes} classes)`);
        notifyChanged(); onImported();
      }
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(null); }
  }

  return (
    <div className="library">
      <div className="toolbar">
        <input aria-label="Search ontologies" placeholder="Search ontologies… (FIBO, loans, manufacturing, sensors)" value={filter} onChange={(e) => setFilter(e.target.value)} style={{ maxWidth: 380 }} />
        <label>Mode <select value={mode} onChange={(e) => setMode(e.target.value as any)}>
          <option value="merge">merge into current</option><option value="replace">replace current</option>
        </select></label>
        <span className="hint">Downloads from the publishers&apos; GitHub repositories and follows <code>owl:imports</code>. Original IRIs are kept.</span>
      </div>
      {domains.map(([domain, list]) => (
        <div key={domain}>
          <h4>{ICON[domain] ?? '📚'} {domain}</h4>
          <div className="pack-grid">
            {list.map((p) => (
              <div key={p.id} className="pack">
                <div className="pack-head"><b>{p.name}</b><span className="tag">{p.license}</span></div>
                <p className="desc">{p.description}</p>
                <p className="muted small">{p.publisher} · <a href={p.homepage} target="_blank" rel="noreferrer">source</a></p>
                {preview[p.id] && (
                  <div className="pack-preview small">
                    <b>{preview[p.id].report.classes}</b> classes · <b>{preview[p.id].report.relations}</b> relations ·{' '}
                    {preview[p.id].report.files} files{preview[p.id].report.unresolved_imports ? ` (${preview[p.id].report.unresolved_imports} imports not reachable)` : ''}
                    <div className="chips">{preview[p.id].sample_classes.slice(0, 10).map((c) => <span key={c} className="chip">{c}</span>)}</div>
                  </div>
                )}
                <div className="row">
                  <button className="ghost" disabled={!!busy} onClick={() => run(p, true)}>{busy === p.id + ':dry' ? 'Loading…' : 'Preview'}</button>
                  <button disabled={!!busy} onClick={() => run(p, false)}>{busy === p.id ? 'Importing…' : 'Import'}</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
