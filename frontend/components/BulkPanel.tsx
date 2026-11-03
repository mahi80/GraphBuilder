'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, post } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';

type Inbox = { inbox: string; exists: boolean; error?: string; folders: { path: string; files: number }[] };
type Progress = {
  documents: Record<string, number>; jobs: Record<string, number>; candidates: Record<string, number>;
  auto_approved: number; pending_chunks: number; avg_chunk_seconds: number | null; active_workers: number; eta_minutes: number | null;
};

export default function BulkPanel({ ws }: { ws: string }) {
  const [inbox, setInbox] = useState<Inbox | null>(null);
  const [folder, setFolder] = useState('');
  const [rounds, setRounds] = useState(10);
  const [minSupport, setMinSupport] = useState(2);
  const [induce, setInduce] = useState(true);
  const [autoApprove, setAutoApprove] = useState('0.9');
  const [prog, setProg] = useState<Progress | null>(null);
  const [msg, setMsg] = useState('');
  const [starting, setStarting] = useState(false);

  const loadProgress = useCallback(() => api<Progress>(`/workspaces/${ws}/progress`).then(setProg), [ws]);
  useEffect(() => {
    api<Inbox>('/inbox').then(setInbox).catch(() => {});
    loadProgress().catch(() => {});
    return startPolling(loadProgress, 5000);
  }, [loadProgress]);

  async function start() {
    if (starting) return;
    setStarting(true); setMsg('');
    try {
      const threshold = autoApprove === '' ? null : Number(autoApprove);
      const r = await post(`/workspaces/${ws}/autobuild`, {
        path: folder, induce, rounds, min_support: minSupport, auto_apply_ontology: true, auto_approve_threshold: threshold,
      });
      setMsg(`Auto-build started (job ${r.job_id.slice(0, 8)}). Ingest → learn ontology → extract; progress below.`);
    } catch (e) { setMsg(errMsg(e)); } finally { setStarting(false); }
  }

  const total = prog ? Object.values(prog.documents).reduce((a, b) => a + b, 0) : 0;
  const done = prog?.documents?.done ?? 0;

  return (
    <section className="card">
      <h3>Bulk auto-build (hundreds–thousands of documents)</h3>
      {!inbox?.exists ? (
        <p className="hint">
          Put files in the server inbox folder (<code>{inbox?.inbox ?? './data/inbox'}</code>; with Docker that's <code>./data/inbox</code> in the repo),
          or use the CLI: <code>python -m graphbuilder.cli autobuild ./pdfs --ws {ws}</code>.
        </p>
      ) : (
        <>
          <div className="row wrap">
            <label>Folder <select value={folder} onChange={(e) => setFolder(e.target.value)}>
              {inbox.folders.map((f) => <option key={f.path} value={f.path}>{f.path || '(inbox root)'} — {f.files} files</option>)}
            </select></label>
          </div>
          <div className="row wrap">
            <label><input type="checkbox" checked={induce} onChange={(e) => setInduce(e.target.checked)} /> Learn ontology from corpus</label>
            <label>rounds <input type="number" min={1} max={50} value={rounds} onChange={(e) => setRounds(+e.target.value)} style={{ width: 70 }} /></label>
            <label>min support <input type="number" min={1} max={50} value={minSupport} onChange={(e) => setMinSupport(+e.target.value)} style={{ width: 70 }} /></label>
            <label>auto-approve ≥ <input value={autoApprove} onChange={(e) => setAutoApprove(e.target.value)} style={{ width: 60 }} placeholder="off" /></label>
          </div>
          <button onClick={start} disabled={starting}>{starting ? 'Starting…' : 'Start auto-build'}</button>
          <p className="hint">Auto-approve only commits facts whose evidence was found verbatim, that pass ontology validation and meet the threshold. Everything else waits in Review. Leave it empty to review every fact.</p>
        </>
      )}
      {msg && <p className="muted">{msg}</p>}
      {prog && total > 0 && (
        <div className="progress-box">
          <progress value={done} max={total} />
          <div className="row wrap small">
            <span><b>{done}</b>/{total} documents extracted</span>
            <span>{prog.pending_chunks} chunks left</span>
            {prog.avg_chunk_seconds && <span>{prog.avg_chunk_seconds}s/chunk × {prog.active_workers} worker(s)</span>}
            {prog.eta_minutes !== null && prog.pending_chunks > 0 && <span>ETA ~{prog.eta_minutes < 120 ? `${prog.eta_minutes} min` : `${(prog.eta_minutes / 60).toFixed(1)} h`}</span>}
          </div>
          <div className="row wrap small">
            <span className="ok">{prog.auto_approved} auto-approved</span>
            <span>{prog.candidates.approved ?? 0} approved total</span>
            <span className="warn">{prog.candidates.pending ?? 0} awaiting review</span>
            <span>{prog.candidates.rejected ?? 0} rejected</span>
            {prog.documents.failed ? <span className="err-small">{prog.documents.failed} failed docs</span> : null}
          </div>
        </div>
      )}
    </section>
  );
}
