'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { errMsg } from '@/lib/util';
import { ErrorBox, Loading, Section } from '../ui';

type Settings = {
  groups: { name: string; items: { key: string; label: string; value: string; how_to_change: string }[] }[];
  secrets: { name: string; set: boolean; where: string }[];
};

export default function SettingsTab() {
  const [data, setData] = useState<Settings | null>(null);
  const [err, setErr] = useState('');
  const load = useCallback(async () => {
    try { setData(await api<Settings>('/admin/settings')); setErr(''); } catch (e) { setErr(errMsg(e)); }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (err) return <ErrorBox text={err} onRetry={load} />;
  if (!data) return <Loading what="Loading settings" />;

  return (
    <div>
      <p className="muted small page-intro">What the app is running with right now. These are set when the app is deployed, so they are read-only
        here; the last column says who or what changes each one.</p>
      <Section title="Secrets" help="Keys and passwords are never shown, only whether they are set and where they are kept.">
        {data.secrets.length === 0 ? <p className="muted small">No secrets reported.</p> : (
          <div className="chips">{data.secrets.map((s) => (
            <span key={s.name} className={`pill ${s.set ? 'done' : 'failed'}`} title={s.where}>
              {s.set ? '✓' : '✗'} {s.name}: {s.set ? 'set' : 'not set'}{s.where ? ` · ${s.where}` : ''}</span>))}</div>)}
      </Section>
      {data.groups.length === 0 && <p className="empty">No settings reported.</p>}
      {data.groups.map((g) => (
        <Section key={g.name} title={g.name}>
          <table className="tbl">
            <thead><tr><th style={{ width: '30%' }}>Setting</th><th style={{ width: '25%' }}>Value</th><th>How to change it</th></tr></thead>
            <tbody>{g.items.map((it) => (
              <tr key={it.key}><td>{it.label}<div className="muted small mono">{it.key}</div></td>
                <td className="mono">{it.value === '' ? <span className="muted">(empty)</span> : it.value}</td>
                <td className="small">{it.how_to_change}</td></tr>))}</tbody>
          </table>
        </Section>))}
    </div>
  );
}
