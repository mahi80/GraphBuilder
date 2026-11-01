'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import BulkPanel from '@/components/BulkPanel';
import { api, Job, post } from '@/lib/api';

type Doc = { id: string; filename: string; status: string; error: string; chunks: number; created_at: string };

export default function IngestPage() {
  const { ws } = useParams<{ ws: string }>();
  const [docs, setDocs] = useState<Doc[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [text, setText] = useState('');
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');
  const [llm, setLlm] = useState<any>(null);

  const load = useCallback(async () => {
    const [d, j] = await Promise.all([api<Doc[]>(`/workspaces/${ws}/documents`), api<Job[]>(`/workspaces/${ws}/jobs`)]);
    setDocs(d); setJobs(j);
  }, [ws]);

  useEffect(() => { api('/llm').then(setLlm).catch(() => {}); }, []);
  useEffect(() => { load().catch((e) => setMsg(String(e))); const t = setInterval(() => load().catch(() => {}), 3000); return () => clearInterval(t); }, [load]);

  async function upload(files: FileList | null) {
    if (!files?.length) return;
    setBusy(true); setMsg('');
    try {
      for (const f of Array.from(files)) {
        const fd = new FormData();
        fd.append('file', f);
        fd.append('extract', 'true');
        const r = await api(`/workspaces/${ws}/documents`, { method: 'POST', body: fd });
        setMsg(r.duplicate ? `${f.name}: already ingested` : `${f.name}: ${r.chunks} chunks queued${redactMsg(r.redactions)}`);
      }
      await load();
    } catch (e) { setMsg(String(e)); } finally { setBusy(false); }
  }

  async function submitText() {
    if (!text.trim()) return;
    setBusy(true); setMsg('');
    try {
      const r = await post(`/workspaces/${ws}/documents/text`, { title: title || 'pasted', text });
      setMsg(r.duplicate ? 'Already ingested' : `${r.chunks} chunks queued${redactMsg(r.redactions)}`);
      setText(''); setTitle('');
      await load();
    } catch (e) { setMsg(String(e)); } finally { setBusy(false); }
  }

  return (
    <div className="grid2">
      <div>
      <BulkPanel ws={ws} />
      <section className="card">
        <h3>Add documents</h3>
        <label className="drop">
          <input type="file" multiple accept=".pdf,.txt,.md,.html,.htm,.csv,.json" onChange={(e) => upload(e.target.files)} disabled={busy} />
          <span>Drop or choose PDF / TXT / MD / HTML files</span>
        </label>
        <input placeholder="Title (optional)" value={title} onChange={(e) => setTitle(e.target.value)} />
        <textarea rows={10} placeholder="…or paste text" value={text} onChange={(e) => setText(e.target.value)} />
        <button onClick={submitText} disabled={busy || !text.trim()}>Extract</button>
        {msg && <p className="muted">{msg}</p>}
        {llm && (
          <div className="llm-box">
            <b>LLM:</b> {llm.provider}
            {Object.entries(llm.routes as Record<string, string>).map(([k, v]) => <span key={k} className="tag">{k}: {v}</span>)}
            {llm.embedding_model && <span className="tag">embed: {llm.embedding_model}</span>}
            {llm.reachable === false && <div className="err-small">Ollama not reachable: {llm.error}</div>}
            {llm.missing_models?.length > 0 && <div className="err-small">Not pulled: {llm.missing_models.map((m: string) => `ollama pull ${m}`).join(' · ')}</div>}
            {llm.provider === 'fake' && <div className="err-small">No LLM configured — set GB_LLM_PROVIDER (e.g. ollama).</div>}
          </div>
        )}
        <p className="hint">PII (PAN, Aadhaar, card, phone, email) is redacted before any LLM call. Every extracted fact goes to Review.</p>
      </section>
      </div>
      <section className="card">
        <h3>Documents</h3>
        <table>
          <thead><tr><th>File</th><th>Chunks</th><th>Status</th></tr></thead>
          <tbody>
            {docs.map((d) => (
              <tr key={d.id}>
                <td>{d.filename}</td><td>{d.chunks}</td>
                <td><span className={`pill ${d.status}`}>{d.status}</span>{d.error && <div className="err-small">{d.error}</div>}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <h3>Jobs</h3>
        <table>
          <thead><tr><th>Kind</th><th>Progress</th><th>Status</th><th>Result</th></tr></thead>
          <tbody>
            {jobs.map((j) => (
              <tr key={j.id}>
                <td>{j.kind}</td>
                <td><progress value={j.progress} max={1} /></td>
                <td><span className={`pill ${j.status}`}>{j.status}</span></td>
                <td className="muted">
                  {j.kind === 'autobuild' && j.result?.extraction_jobs !== undefined
                    ? `ingested ${j.result.ingest?.ingested ?? 0}, ontology v${j.result.induce?.applied_version ?? '-'}, ${j.result.extraction_jobs} extraction jobs`
                    : j.kind === 'extract_document' && j.result?.candidates !== undefined
                    ? `${j.result.candidates} candidates, ${j.result.auto_approved} auto-approved`
                    : j.error || ''}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}

function redactMsg(r?: Record<string, number>) {
  if (!r || !Object.keys(r).length) return '';
  return ` · redacted ${Object.entries(r).map(([k, v]) => `${v} ${k}`).join(', ')}`;
}
