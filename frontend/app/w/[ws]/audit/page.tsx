'use client';

import { useParams } from 'next/navigation';
import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { errMsg } from '@/lib/util';

type Event = { id: number; actor: string; action: string; target_type: string; target_id: string; details: any; created_at: string };
type Usage = { purpose: string; calls: number; input_tokens: number; output_tokens: number; avg_latency_ms: number };

export default function AuditPage() {
  const { ws } = useParams<{ ws: string }>();
  const [events, setEvents] = useState<Event[]>([]);
  const [usage, setUsage] = useState<Usage[]>([]);
  const [action, setAction] = useState('');
  const [err, setErr] = useState('');

  useEffect(() => {
    const q = new URLSearchParams({ limit: '300' });
    if (action) q.set('action', action);
    api<Event[]>(`/workspaces/${ws}/audit?${q}`).then(setEvents).catch((e) => setErr(errMsg(e)));
    api<Usage[]>(`/workspaces/${ws}/usage`).then(setUsage).catch(() => {});
  }, [ws, action]);

  return (
    <div className="grid2 wide-left">
      <section className="card">
        <div className="toolbar">
          <h3>Audit trail</h3>
          <select value={action} onChange={(e) => setAction(e.target.value)}>
            <option value="">all actions</option>
            {['candidate.approve', 'candidate.auto_approve', 'candidate.reject', 'candidate.edit', 'document.upload',
              'document.extracted', 'ontology.version', 'graph.delete_node', 'chat.ask'].map((a) => <option key={a}>{a}</option>)}
          </select>
        </div>
        {err && <div className="error">{err}</div>}
        <table>
          <thead><tr><th>When</th><th>Who</th><th>Action</th><th>Target</th><th>Details</th></tr></thead>
          <tbody>
            {events.map((e) => (
              <tr key={e.id}>
                <td className="muted small">{new Date(e.created_at).toLocaleString()}</td>
                <td>{e.actor}</td><td>{e.action}</td>
                <td className="muted small">{e.target_type} {e.target_id.slice(0, 10)}</td>
                <td className="mono small">{JSON.stringify(e.details).slice(0, 160)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="card">
        <h3>LLM usage</h3>
        <table>
          <thead><tr><th>Purpose</th><th>Calls</th><th>In tok</th><th>Out tok</th><th>Avg ms</th></tr></thead>
          <tbody>
            {usage.map((u) => (
              <tr key={u.purpose}><td>{u.purpose}</td><td>{u.calls}</td><td>{u.input_tokens}</td><td>{u.output_tokens}</td><td>{u.avg_latency_ms}</td></tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}
