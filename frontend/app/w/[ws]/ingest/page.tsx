'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import BulkPanel from '@/components/BulkPanel';
import { toast } from '@/components/Toast';
import { api, Job, notifyChanged, post, SAMPLE_TEXT } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';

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
  const [drag, setDrag] = useState(false);

  const seen = useRef<Record<string, string>>({});
  const load = useCallback(async () => {
    const [d, j] = await Promise.all([api<Doc[]>(`/workspaces/${ws}/documents`), api<Job[]>(`/workspaces/${ws}/jobs`)]);
    setDocs(d); setJobs(j);
    // announce jobs that just finished
    for (const job of j) {
      const before = seen.current[job.id];
      if (before && before !== job.status && (job.status === 'done' || job.status === 'failed')) {
        if (job.status === 'failed') toast(`${job.kind} failed: ${job.error}`, 'err');
        else if (job.kind === 'extract_document') toast(`Extraction done: ${job.result?.candidates ?? 0} facts proposed${job.result?.auto_approved ? `, ${job.result.auto_approved} auto-approved` : ''} → Review`);
        else toast(`${job.kind} finished`);
        notifyChanged();
      }
      seen.current[job.id] = job.status;
    }
  }, [ws]);

  useEffect(() => { api('/llm').then(setLlm).catch(() => {}); }, []);
  useEffect(() => { load().catch((e) => setMsg(errMsg(e))); return startPolling(load, 3000); }, [load]);

  const busyRef = useRef(false);
  async function upload(files: FileList | File[] | null) {
    if (!files?.length || busyRef.current) return;
    busyRef.current = true;
    setBusy(true); setMsg('');
    try {
      for (const f of Array.from(files)) {
        const fd = new FormData();
        fd.append('file', f);
        fd.append('extract', 'true');
        const r = await api(`/workspaces/${ws}/documents`, { method: 'POST', body: fd });
        const m = r.zip ? `${f.name}: package with ${r.files} files unpacked — ingesting (DITA maps become one document each)`
          : r.duplicate ? `${f.name}: already ingested` : `${f.name}: ${r.chunks} chunks queued${redactMsg(r.redactions)}`;
        setMsg(m); toast(m, r.duplicate ? 'info' : 'ok');
      }
      await load(); notifyChanged();
    } catch (e) { setMsg(errMsg(e)); toast(errMsg(e), 'err'); } finally { busyRef.current = false; setBusy(false); }
  }

  async function submitText() {
    if (!text.trim()) return;
    setBusy(true); setMsg('');
    try {
      const r = await post(`/workspaces/${ws}/documents/text`, { title: title || 'pasted', text });
      const m = r.duplicate ? 'Already ingested' : `${r.chunks} chunk(s) queued for extraction${redactMsg(r.redactions)}`;
      setMsg(m); toast(m, r.duplicate ? 'info' : 'ok');
      setText(''); setTitle('');
      await load(); notifyChanged();
    } catch (e) { setMsg(errMsg(e)); toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }

  return (
    <div className="grid2">
      <div>
      <BulkPanel ws={ws} />
      <section className="card">
        <h3>Add documents</h3>
        <label className={drag ? 'drop over' : 'drop'}
          onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)}
          onDrop={(e) => { e.preventDefault(); setDrag(false); if (!busy) upload(e.dataTransfer.files); }}>
          <input type="file" multiple accept=".pdf,.docx,.pptx,.xlsx,.xls,.ods,.odt,.odp,.csv,.tsv,.txt,.md,.html,.htm,.json,.jsonl,.eml,.png,.jpg,.jpeg,.tif,.tiff,.mp3,.wav,.m4a,.dita,.ditamap,.bookmap,.xml,.zip" onChange={(e) => { const fs = Array.from(e.target.files ?? []); e.target.value = ''; upload(fs); }} disabled={busy} />
          <span className="drop-icon">⇪</span>
          <span>{drag ? 'Release to upload' : 'Drag & drop PDF, HTML, TXT, DITA topics/maps or a .zip documentation package — or click to choose'}</span>
        </label>
        <input aria-label="Title" placeholder="Title (optional)" value={title} onChange={(e) => setTitle(e.target.value)} />
        <textarea rows={10} aria-label="Document text" placeholder="…or paste text" value={text} onChange={(e) => setText(e.target.value)} />
        <div className="row">
          <button onClick={submitText} disabled={busy || !text.trim()}>{busy ? 'Working…' : 'Extract facts'}</button>
          <button className="ghost" onClick={() => { setText(SAMPLE_TEXT); setTitle('hdfc-sample'); }}>Load sample text</button>
        </div>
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
                    : j.kind === 'ingest_folder' && j.result?.files !== undefined
                    ? `${j.result.ingested} docs${j.result.maps ? ` (${j.result.maps} DITA maps, ${j.result.topics} topics, ${j.result.glossary_terms} glossary terms)` : ''}${j.result.failed ? `, ${j.result.failed} failed` : ''}`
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
