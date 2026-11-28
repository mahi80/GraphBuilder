'use client';

import { useCallback, useEffect, useState } from 'react';
import { toast } from '@/components/Toast';
import { api } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { cronToWords, download, Workspace } from '../types';
import { CopyBox, ErrorBox, Loading, Section, useConfirm } from '../ui';
import { startSync } from './Runs';

type Integrations = {
  public_url: string; api_base: string;
  sync: { nightly_cron: string; nightly_job: string; manual_job: string; how_to_change: string };
  adf: { pipeline_download: string; app_id_uri: string; steps: string[] };
  blob: { enabled: boolean; container: string };
  retrieval_api: { url: string; example: Record<string, unknown> };
};

export default function ScheduleTab({ go }: { go: (tab: string) => void }) {
  const [data, setData] = useState<Integrations | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState('');
  const [ws, setWs] = useState('');
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const { ask, dialog } = useConfirm();

  const load = useCallback(async () => {
    try { setData(await api<Integrations>('/admin/integrations')); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, []);
  useEffect(() => { load(); api<Workspace[]>('/workspaces').then(setWorkspaces).catch(() => {}); }, [load]);

  async function runNow() {
    setBusy('run');
    try { await startSync({}); go('runs'); } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function downloadPipeline() {
    if (!data || busy) return;
    setBusy('adf');
    // the contract gives the path with its /api prefix; api() adds /api itself
    const base = (data.adf.pipeline_download || '/api/admin/integrations/adf-pipeline').replace(/^\/api(?=\/)/, '');
    try {
      const body = await api<unknown>(`${base}${ws ? `${base.includes('?') ? '&' : '?'}workspace=${encodeURIComponent(ws)}` : ''}`);
      download(`graphbuilder-sync-pipeline${ws ? `-${ws}` : ''}.json`, typeof body === 'string' ? body : JSON.stringify(body, null, 2), 'application/json');
      toast('Pipeline downloaded: import it in Data Factory Studio');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!data) return <Loading what="Loading schedule and integrations" />;
  const words = data.sync.nightly_cron ? cronToWords(data.sync.nightly_cron) : null;

  return (
    <div>
      <div className="grid2">
        <Section title="Automatic sync" help="All enabled indexes are synced on a schedule, so the graph keeps up with changes in the search indexes.">
          {data.sync.nightly_cron ? (
            <p style={{ fontSize: 16, margin: '4px 0 8px' }}>Runs <b>{words ?? <code>{data.sync.nightly_cron}</code>}</b>
              {words && <span className="muted small"> (schedule <code>{data.sync.nightly_cron}</code>)</span>}</p>
          ) : <p className="warn">No automatic schedule is set.</p>}
          <table className="tbl"><tbody>
            <tr><th>Scheduled job</th><td className="mono">{data.sync.nightly_job || '—'}</td></tr>
            <tr><th>Manual job</th><td className="mono">{data.sync.manual_job || '—'}</td></tr>
            <tr><th>How to change the time</th><td className="small">{data.sync.how_to_change || '—'}</td></tr>
          </tbody></table>
          <div className="row">
            <button disabled={!!busy} onClick={() => ask('Sync every enabled index now? Indexes already syncing are not started twice.', runNow, { yes: 'Run now' })}>
              {busy === 'run' ? 'Starting…' : 'Run now'}</button>
            <span className="hint">Same as &ldquo;Sync everything&rdquo; on the Runs tab.</span>
          </div>
        </Section>

        <Section title="Export storage" help="Where graph exports are written for other systems to pick up.">
          <p>{data.blob.enabled ? <span className="pill done">connected</span> : <span className="pill">not set up</span>}
            {data.blob.container && <> container <code>{data.blob.container}</code></>}</p>
          {!data.blob.enabled && <p className="hint">Ask your platform team to enable blob storage in the deployment settings.</p>}
          <h4>App address</h4>
          <CopyBox label="App URL" text={data.public_url} />
          <div style={{ height: 6 }} />
          <CopyBox label="API base URL" text={data.api_base} />
        </Section>
      </div>

      <Section title="Azure Data Factory" help="Prefer to run syncs from your own Data Factory (e.g. right after the search indexes are rebuilt)? Follow these steps.">
        {data.adf.steps.length > 0
          ? <ol className="small" style={{ lineHeight: 1.6 }}>{data.adf.steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
          : <p className="muted small">No steps provided.</p>}
        <div className="toolbar">
          <label className="small">Product line
            <select value={ws} onChange={(e) => setWs(e.target.value)}>
              <option value="">all indexes</option>
              {workspaces.map((w) => <option key={w.id} value={w.id}>{w.name || w.id}</option>)}</select></label>
          <button disabled={!!busy} onClick={downloadPipeline}>{busy === 'adf' ? 'Preparing…' : 'Download pipeline file'}</button>
          <span className="hint">already filled in with this app&apos;s address and sign-in audience</span>
        </div>
        <h4>Application ID URI <span className="hint">(the token audience Data Factory signs in with)</span></h4>
        <CopyBox label="Application ID URI" text={data.adf.app_id_uri} />
      </Section>

      <Section title="Retrieval API for your chatbot" help="Your chatbot can ask this app for the best chunks for a question. Send a POST request with JSON like the example.">
        <h4>Address</h4>
        <CopyBox label="Retrieval API URL" text={data.retrieval_api.url} />
        <h4>Example request</h4>
        <CopyBox label="example request JSON" pre text={JSON.stringify(data.retrieval_api.example ?? {}, null, 2)} />
        <p className="hint">Calls need a token for the application ID URI above. Try questions first with the retrieval tester on a workspace&apos;s AI Search page.</p>
      </Section>
      {dialog}
    </div>
  );
}
