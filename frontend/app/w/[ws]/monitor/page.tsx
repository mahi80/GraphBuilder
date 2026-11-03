'use client';

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, notifyChanged, post } from '@/lib/api';
import { errMsg } from '@/lib/util';

type Alert = {
  id: string; kind: string; severity: 'critical' | 'warning' | 'info'; title: string; detail: any; diagnosis: string;
  suggestion: string; auto_action: string; status: string; count: number; first_seen: string; last_seen: string;
};

const ICON = { critical: '🔴', warning: '🟠', info: '🔵' } as const;

export default function MonitorPage() {
  const { ws } = useParams<{ ws: string }>();
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [paused, setPaused] = useState<any>(null);
  const [status, setStatus] = useState<'active' | 'resolved' | 'all'>('active');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    const r = await api<{ alerts: Alert[]; auto_approve_paused: any }>(`/workspaces/${ws}/alerts?status=${status}`);
    setAlerts(r.alerts); setPaused(r.auto_approve_paused);
  }, [ws, status]);

  useEffect(() => { load().catch((e) => toast(errMsg(e), 'err')); const t = setInterval(() => load().catch(() => {}), 10000); return () => clearInterval(t); }, [load]);

  async function runNow() {
    setBusy(true);
    try {
      const r = await post(`/workspaces/${ws}/monitor/run`);
      toast(r.new_alerts ? `${r.new_alerts} new problem(s) found` : `Checks complete — ${r.findings} active finding(s)`, r.new_alerts ? 'err' : 'ok');
      await load(); notifyChanged();
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }

  async function act(a: Alert, action: 'ack' | 'resolve') {
    try {
      await post(`/workspaces/${ws}/alerts/${a.id}/${action}`);
      toast(action === 'ack' ? 'Acknowledged' : 'Marked resolved', 'info'); await load(); notifyChanged();
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  async function restore(v: number) {
    try {
      const r = await post(`/workspaces/${ws}/ontology/versions/${v}/restore`);
      toast(`Restored ontology as v${r.version}`);
    } catch (e) { toast(errMsg(e), 'err'); return; }
    await runNow();
  }

  async function resume() {
    try {
      await post(`/workspaces/${ws}/monitor/resume-auto-approve`);
      toast('Auto-approve resumed'); await load();
    } catch (e) { toast(errMsg(e), 'err'); }
  }

  const counts = alerts.filter((a) => a.status !== 'resolved').reduce((m, a) => ({ ...m, [a.severity]: (m[a.severity] ?? 0) + 1 }), {} as Record<string, number>);

  return (
    <div className="monitor">
      <section className="card">
        <div className="toolbar">
          <h3 style={{ margin: 0 }}>🛡️ Build monitor</h3>
          <span className="muted small">Watches jobs, LLM health, extraction quality and ontology changes · auto-checks every minute</span>
          <div className="spacer" />
          <span className="sev-count critical">{counts.critical ?? 0} critical</span>
          <span className="sev-count warning">{counts.warning ?? 0} warning</span>
          <span className="sev-count info">{counts.info ?? 0} info</span>
          <select value={status} onChange={(e) => setStatus(e.target.value as any)}>
            <option value="active">active</option><option value="resolved">resolved</option><option value="all">all</option>
          </select>
          <button onClick={runNow} disabled={busy}>{busy ? 'Checking…' : 'Run checks now'}</button>
        </div>
        {paused && (
          <div className="banner warn-banner">
            ⏸ Auto-approve is <b>paused</b> for this workspace — {paused.reason}. New facts go to Review.
            <button className="small-btn" onClick={resume}>Resume auto-approve</button>
          </div>
        )}
      </section>
      {alerts.length === 0 && <div className="card empty">✅ All clear — no problems detected.</div>}
      {alerts.map((a) => (
        <section key={a.id} className={`card alert ${a.severity} ${a.status}`}>
          <div className="alert-head">
            <span className="sev">{ICON[a.severity]}</span>
            <b>{a.title}</b>
            {a.count > 1 && <span className="tag">seen {a.count}×</span>}
            <span className="tag">{a.kind.replace(/_/g, ' ')}</span>
            {a.status !== 'open' && <span className="tag">{a.status}</span>}
            <div className="spacer" />
            <span className="muted small">{new Date(a.last_seen).toLocaleString()}</span>
          </div>
          {a.diagnosis && <p className="diag">🤖 {a.diagnosis}</p>}
          <p className="sugg">👉 {a.suggestion}</p>
          {a.auto_action && <p className="fixed">✔ Auto-fix: {a.auto_action}</p>}
          {a.detail?.documents && <p className="muted small">Documents: {a.detail.documents.map((d: any) => d.filename ?? d).slice(0, 5).join(', ')}</p>}
          <div className="row">
            {a.kind === 'ontology_shrank' && a.status !== 'resolved' && <button onClick={() => restore(a.detail.restore_version)}>Restore v{a.detail.restore_version}</button>}
            {a.kind === 'ontology_gap' && <a className="button ghost" href={`/w/${ws}/ontology`}>Open ontology</a>}
            {(a.kind === 'hallucination_spike' || a.kind === 'invalid_spike') && <a className="button ghost" href={`/w/${ws}/review`}>Open review</a>}
            {a.status === 'open' && <button className="ghost" onClick={() => act(a, 'ack')}>Acknowledge</button>}
            {a.status !== 'resolved' && <button className="ghost" onClick={() => act(a, 'resolve')}>Resolve</button>}
          </div>
        </section>
      ))}
    </div>
  );
}
