'use client';

// Connectors: bring data in automatically. Contract: docs/features/connectors.md.

import { useParams } from 'next/navigation';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';
import { api, getMe, Job, notifyChanged, post, put } from '@/lib/api';
import { errMsg, startPolling } from '@/lib/util';
import { CopyBox, ErrorBox, Loading, Modal, Section, StatusPill, useConfirm } from '@/app/admin/ui';

type Field = { name: string; label: string; type: 'string' | 'text' | 'url' | 'number' | 'boolean' | 'list' | 'choice';
  required: boolean; secret_env: boolean; help: string; default: unknown; choices?: string[] };
type Kind = { kind: string; label: string; description: string; fields: Field[] };
type RunStats = { listed?: number; new?: number; changed?: number; unchanged?: number; gone?: number; failed?: number;
  duplicates?: number; truncated?: boolean; errors?: string[]; error?: string; hint?: string; seconds?: number;
  created?: number; updated?: number };
type Connector = { id: string; kind: string; name: string; config: Record<string, unknown>; schedule_minutes: number;
  enabled: boolean; last_run_at: string | null; last_status: '' | 'ok' | 'partial' | 'failed'; last_error: string;
  last_stats: RunStats | null; created_by: string; running_job_id: string | null; items?: number };
type TestItem = { external_id: string; title: string; filename?: string; url: string; updated_at: string | null;
  bytes?: number; error?: string };
type TestResult = { ok: boolean; error: string; hint: string; items: TestItem[] };
type Item = { external_id: string; title: string; url: string; status: 'active' | 'gone'; document_id: string | null;
  updated_at: string | null; synced_at: string | null };
type Watch = { jobId: string; since: string | null; reused: boolean; progress: number; status: string };

const LEVEL: Record<string, number> = { viewer: 0, reviewer: 1, editor: 2, admin: 3 };
const ENV_PREFIX = 'GB_CONN_';
const SCHEDULES: [number, string][] = [[0, 'Only when I press "Run now"'], [15, 'Every 15 minutes'], [60, 'Every hour'],
  [360, 'Every 6 hours'], [1440, 'Every day'], [10080, 'Every week']];
const MAX_SCHEDULE = 44640;
const PAGE = 50;

const when = (iso: string | null | undefined) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
};
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
const safeUrl = (u: string) => /^https?:\/\//i.test(u) ? u : '';
const size = (b: number) => b >= 1048576 ? `${(b / 1048576).toFixed(1)} MB` : b >= 1024 ? `${Math.round(b / 1024)} kB` : `${b} bytes`;

/** 0 → "only when you run it", 90 → "every 90 minutes", 1440 → "every day" */
function scheduleWords(minutes: number): string {
  if (!minutes) return 'Manual only';
  if (minutes % 10080 === 0) return minutes === 10080 ? 'Every week' : `Every ${minutes / 10080} weeks`;
  if (minutes % 1440 === 0) return minutes === 1440 ? 'Every day' : `Every ${minutes / 1440} days`;
  if (minutes % 60 === 0) return minutes === 60 ? 'Every hour' : `Every ${minutes / 60} hours`;
  return minutes === 1 ? 'Every minute' : `Every ${minutes} minutes`;
}

function statsWords(c: Pick<Connector, 'kind' | 'last_stats'>): string {
  const s = c.last_stats;
  if (!s || !Object.keys(s).length) return '';
  if (c.kind === 'push') {
    return `last push: ${s.created ?? 0} new · ${s.updated ?? 0} updated · ${s.unchanged ?? 0} unchanged`
      + (s.failed ? ` · ${s.failed} failed` : '');
  }
  const parts = [`${s.listed ?? 0} found`, `${s.new ?? 0} new`, `${s.changed ?? 0} changed`, `${s.unchanged ?? 0} unchanged`];
  if (s.gone) parts.push(`${s.gone} gone`);
  if (s.duplicates) parts.push(`${s.duplicates} already known`);
  if (s.failed) parts.push(`${s.failed} failed`);
  return parts.join(' · ') + (s.truncated ? ' · stopped at the item limit' : '');
}

const STATUS: Record<string, [string, string]> = { ok: ['ok', 'ok'], partial: ['warn', 'partly done'], failed: ['failed', 'failed'] };

// ── add / edit form ──────────────────────────────────────────────────────────
type FormValues = Record<string, string | boolean>;

function initialValues(kind: Kind, config?: Record<string, unknown>): FormValues {
  const out: FormValues = {};
  for (const f of kind.fields) {
    const v = config && f.name in config ? config[f.name] : f.default;
    if (f.type === 'boolean') out[f.name] = !!v;
    else if (f.type === 'list') out[f.name] = Array.isArray(v) ? v.join('\n') : typeof v === 'string' ? v : '';
    else out[f.name] = v == null ? '' : String(v);
  }
  return out;
}

/** Form values → config for the API, or the first problem in plain words. */
function buildConfig(kind: Kind, values: FormValues): { config: Record<string, unknown> } | { problem: string } {
  const config: Record<string, unknown> = {};
  for (const f of kind.fields) {
    const raw = values[f.name];
    if (f.type === 'boolean') { config[f.name] = !!raw; continue; }
    const text = String(raw ?? '').trim();
    if (!text) {
      if (f.required) return { problem: `"${f.label}" is required.` };
      continue;
    }
    if (f.secret_env) {
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(text)) {
        return { problem: `"${f.label}" must be the NAME of an environment variable (for example ${ENV_PREFIX}TOKEN), never the secret itself.` };
      }
      config[f.name] = text;
    } else if (f.type === 'number') {
      const n = Number(text);
      if (!Number.isInteger(n) || n < 0) return { problem: `"${f.label}" must be a whole number, 0 or more.` };
      config[f.name] = n;
    } else if (f.type === 'list') {
      config[f.name] = text.split(/[\n,]+/).map((x) => x.trim()).filter(Boolean);
    } else config[f.name] = text;
  }
  return { config };
}

function FieldInput({ f, value, onChange, disabled }: { f: Field; value: string | boolean; onChange: (v: string | boolean) => void;
  disabled: boolean }) {
  const id = `conn-f-${f.name}`;
  const helpId = `${id}-help`;
  const label = <>{f.label}{f.required && <span className="err-small" aria-hidden="true"> *</span>}</>;
  if (f.type === 'boolean') {
    return (
      <label className="check span2">
        <input type="checkbox" checked={!!value} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
        <span>{f.label}{f.help && <span className="hint"> · {f.help}</span>}</span>
      </label>
    );
  }
  const text = String(value ?? '');
  const common = { id, value: text, disabled, required: f.required, 'aria-describedby': helpId, style: { width: '100%', marginLeft: 0 } };
  const wide = f.type === 'list' || f.type === 'text' || f.type === 'url' || f.secret_env;
  const badName = f.secret_env && !!text.trim() && !text.trim().startsWith(ENV_PREFIX);
  return (
    <label className={wide ? 'span2' : ''} htmlFor={id}>
      <span>{label}</span>
      {f.type === 'list' || f.type === 'text'
        ? <textarea {...common} rows={f.type === 'list' ? 3 : 2} placeholder={f.type === 'list' ? 'one per line' : ''}
          onChange={(e) => onChange(e.target.value)} />
        : f.type === 'choice'
          ? <select {...common} onChange={(e) => onChange(e.target.value)}>
            {!f.required && !f.default && <option value="">(default)</option>}
            {(f.choices ?? []).map((c) => <option key={c} value={c}>{c}</option>)}</select>
          : f.type === 'number'
            ? <input {...common} type="number" min={0} step={1} onChange={(e) => onChange(e.target.value)} />
            : <input {...common} type="text" autoComplete="off" spellCheck={false} className={f.secret_env ? 'mono' : ''}
              inputMode={f.type === 'url' ? 'url' : undefined}
              placeholder={f.secret_env ? `${ENV_PREFIX}…` : f.type === 'url' ? 'https://…' : ''}
              onChange={(e) => onChange(e.target.value)} />}
      <span className="hint" id={helpId}>
        {f.help}
        {f.secret_env && <>{f.help ? ' ' : ''}<b>Type the name of an environment variable that starts with <code>{ENV_PREFIX}</code></b> (for
          example <code>{ENV_PREFIX}TOKEN</code>), not the secret itself. Your platform team sets the variable on the server.</>}
      </span>
      {badName && <span className="err-small" role="alert">This does not start with {ENV_PREFIX}. If you pasted a password or token, remove it:
        only the variable&apos;s name belongs here.</span>}
    </label>
  );
}

function ConnectorForm({ ws, kinds, editing, onClose, onSaved }: { ws: string; kinds: Kind[]; editing: Connector | null;
  onClose: () => void; onSaved: (c: Connector, created: boolean) => void }) {
  const [kind, setKind] = useState<Kind | null>(() => editing ? kinds.find((k) => k.kind === editing.kind) ?? null : null);
  const [name, setName] = useState(editing?.name ?? '');
  const [minutes, setMinutes] = useState(editing?.schedule_minutes ?? 0);
  const [custom, setCustom] = useState(() => !!editing && !SCHEDULES.some(([m]) => m === editing.schedule_minutes));
  const [enabled, setEnabled] = useState(editing?.enabled ?? true);
  const [values, setValues] = useState<FormValues>(() => (editing && kind ? initialValues(kind, editing.config) : {}));
  const [problem, setProblem] = useState('');
  const [busy, setBusy] = useState(false);
  const isPush = editing?.kind === 'push';

  function choose(k: Kind) { setKind(k); setValues(initialValues(k)); setProblem(''); }

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    let body: Record<string, unknown>;
    if (isPush) body = { enabled };
    else {
      if (!kind) return;
      if (!name.trim()) { setProblem('Give the connector a name.'); return; }
      if (!Number.isInteger(minutes) || minutes < 0 || minutes > MAX_SCHEDULE) {
        setProblem(`The schedule must be between 0 and ${MAX_SCHEDULE} minutes (31 days).`); return;
      }
      const built = buildConfig(kind, values);
      if ('problem' in built) { setProblem(built.problem); return; }
      body = { name: name.trim(), config: built.config, schedule_minutes: minutes, enabled };
      if (!editing) body.kind = kind.kind;
    }
    setProblem(''); setBusy(true);
    try {
      const c = editing ? await put<Connector>(`/workspaces/${ws}/connectors/${editing.id}`, body)
        : await post<Connector>(`/workspaces/${ws}/connectors`, body);
      toast(editing ? `Saved "${c.name}"` : `Added "${c.name}". Press Test to check it, then Run now.`);
      onSaved(c, !editing);
    } catch (err) { setProblem(errMsg(err)); toast(errMsg(err), 'err'); } finally { setBusy(false); }
  }

  const title = editing ? `Edit ${editing.name}` : kind ? `Add connector: ${kind.label}` : 'Add connector';
  return (
    <Modal title={title} onClose={() => { if (!busy) onClose(); }}>
      {!editing && !kind && (
        <>
          <p className="hint" style={{ marginTop: 0 }}>Where should the data come from?</p>
          {kinds.length === 0 && <p className="muted">No connector types are available on this server.</p>}
          <div className="pack-grid">
            {kinds.map((k) => (
              <button key={k.kind} type="button" className="ghost pack" style={{ textAlign: 'left', whiteSpace: 'normal' }}
                onClick={() => choose(k)}>
                <b>{k.label}</b>
                <span className="desc">{k.description}</span>
              </button>
            ))}
          </div>
        </>
      )}
      {isPush && (
        <form onSubmit={save}>
          <p className="hint" style={{ marginTop: 0 }}>This source was created automatically when another system sent data to the Push API.
            It can only be marked enabled or disabled; that does not block new pushes.</p>
          <label className="check"><input type="checkbox" checked={enabled} disabled={busy}
            onChange={(e) => setEnabled(e.target.checked)} />Enabled</label>
          {problem && <div className="error" role="alert">{problem}</div>}
          <div className="row"><div className="spacer" />
            <button type="button" className="ghost" disabled={busy} onClick={onClose}>Cancel</button>
            <button type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save'}</button></div>
        </form>
      )}
      {!isPush && editing && !kind && (
        <div className="error">This server no longer offers the connector type &ldquo;{editing.kind}&rdquo;, so its settings cannot be edited here.</div>
      )}
      {!isPush && kind && (
        <form onSubmit={save} noValidate>
          <p className="hint" style={{ marginTop: 0 }}>{kind.description}</p>
          <div className="form-grid">
            <label htmlFor="conn-name"><span>Name<span className="err-small" aria-hidden="true"> *</span></span>
              <input id="conn-name" value={name} maxLength={200} disabled={busy} required style={{ width: '100%', marginLeft: 0 }}
                placeholder="e.g. Company news feed" onChange={(e) => setName(e.target.value)} />
              <span className="hint">Shown in the list so you can tell connectors apart.</span></label>
            <label htmlFor="conn-schedule"><span>How often</span>
              <select id="conn-schedule" disabled={busy} style={{ width: '100%', marginLeft: 0 }} value={custom ? 'custom' : String(minutes)}
                onChange={(e) => { if (e.target.value === 'custom') setCustom(true); else { setCustom(false); setMinutes(Number(e.target.value)); } }}>
                {SCHEDULES.map(([m, label]) => <option key={m} value={m}>{label}</option>)}
                <option value="custom">Something else…</option>
              </select>
              {custom && <input type="number" min={0} max={MAX_SCHEDULE} step={1} aria-label="Minutes between runs" disabled={busy}
                style={{ width: '100%', marginLeft: 0 }} value={Number.isNaN(minutes) ? '' : minutes}
                onChange={(e) => setMinutes(e.target.value === '' ? NaN : Number(e.target.value))} />}
              <span className="hint">{custom ? `Minutes between runs (0 = manual only, at most ${MAX_SCHEDULE}). ` : ''}
                {Number.isInteger(minutes) ? `${scheduleWords(minutes)}.` : ''}</span></label>
            {kind.fields.map((f) => (
              <FieldInput key={f.name} f={f} value={values[f.name] ?? (f.type === 'boolean' ? false : '')} disabled={busy}
                onChange={(v) => setValues((m) => ({ ...m, [f.name]: v }))} />
            ))}
            <label className="check span2"><input type="checkbox" checked={enabled} disabled={busy}
              onChange={(e) => setEnabled(e.target.checked)} />
              <span>Enabled<span className="hint"> · a disabled connector keeps its settings but does not run</span></span></label>
          </div>
          {problem && <div className="error" role="alert">{problem}</div>}
          <div className="row">
            {!editing && <button type="button" className="ghost" disabled={busy} onClick={() => { setKind(null); setProblem(''); }}>← Other type</button>}
            <div className="spacer" />
            <button type="button" className="ghost" disabled={busy} onClick={onClose}>Cancel</button>
            <button type="submit" disabled={busy}>{busy ? 'Saving…' : editing ? 'Save changes' : 'Add connector'}</button>
          </div>
        </form>
      )}
    </Modal>
  );
}

// ── items drawer ─────────────────────────────────────────────────────────────
function ItemsDrawer({ ws, connector, onClose }: { ws: string; connector: Connector; onClose: () => void }) {
  const [status, setStatus] = useState<'all' | 'active' | 'gone'>('all');
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<{ total: number; items: Item[] } | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setBusy(true);
    try {
      setData(await api(`/workspaces/${ws}/connectors/${connector.id}/items?status=${status}&limit=${PAGE}&offset=${offset}`));
      setErr('');
    } catch (e) { setErr(errMsg(e)); toast(errMsg(e), 'err'); } finally { setBusy(false); }
  }, [ws, connector.id, status, offset]);
  useEffect(() => { load(); }, [load]);

  return (
    <Modal title={`Items of ${connector.name}`} onClose={onClose}>
      <p className="hint" style={{ marginTop: 0 }}>Everything this connector has brought in. &ldquo;Gone&rdquo; means the source no longer has
        the item; its document stays in the workspace.</p>
      <div className="toolbar">
        <label className="small">Show
          <select value={status} disabled={busy} onChange={(e) => { setOffset(0); setStatus(e.target.value as typeof status); }}>
            <option value="all">all items</option><option value="active">active only</option><option value="gone">gone only</option>
          </select></label>
        <div className="spacer" />
        {data && <span className="muted small">{data.total ? `${offset + 1}–${Math.min(offset + PAGE, data.total)} of ${data.total}` : '0 items'}</span>}
        <button className="ghost small-btn" disabled={busy || offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>← Newer</button>
        <button className="ghost small-btn" disabled={busy || !data || offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>Older →</button>
      </div>
      {err ? <ErrorBox text={err} onRetry={load} /> : !data ? <Loading what="Loading items" />
        : data.items.length === 0 ? <div className="empty">{status === 'all' ? 'Nothing yet. Press "Run now" to bring items in.' : `No ${status} items.`}</div>
          : (
            <table className="tbl">
              <thead><tr><th>Status</th><th>Title</th><th>Link</th><th>Brought in</th></tr></thead>
              <tbody>
                {data.items.map((it) => (
                  <tr key={it.external_id}>
                    <td><span className={`pill ${it.status === 'active' ? 'done' : ''}`}>{it.status}</span></td>
                    <td style={{ wordBreak: 'break-word' }}>{it.title || it.external_id}</td>
                    <td style={{ wordBreak: 'break-all' }}>{safeUrl(it.url)
                      ? <a href={it.url} target="_blank" rel="noopener noreferrer">open ↗</a> : <span className="muted">—</span>}</td>
                    <td className="small" style={{ whiteSpace: 'nowrap' }}>{when(it.synced_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
    </Modal>
  );
}

// ── page ─────────────────────────────────────────────────────────────────────
export default function ConnectorsPage() {
  const { ws } = useParams<{ ws: string }>();
  const [level, setLevel] = useState<number | null>(null);
  const [list, setList] = useState<Connector[] | null>(null);
  const [kinds, setKinds] = useState<Kind[]>([]);
  const [err, setErr] = useState('');
  const [meErr, setMeErr] = useState('');
  const [busy, setBusy] = useState('');
  const [form, setForm] = useState<{ editing: Connector | null } | null>(null);
  const [itemsOf, setItemsOf] = useState<Connector | null>(null);
  const [test, setTest] = useState<{ name: string; result: TestResult } | null>(null);
  const [watch, setWatch] = useState<Record<string, Watch>>({});
  const [origin, setOrigin] = useState('');
  const watchRef = useRef(watch);
  watchRef.current = watch;
  const alive = useRef(true);
  const { ask, dialog } = useConfirm();
  const isAdmin = (level ?? -1) >= LEVEL.admin;
  const canUse = (level ?? -1) >= LEVEL.editor;

  const load = useCallback(async () => {
    try {
      const rows = await api<Connector[]>(`/workspaces/${ws}/connectors`);
      if (!alive.current) return;
      setList(rows); setErr('');
      // a sync started earlier (schedule, another tab) is still running: show its progress too
      setWatch((w) => {
        let next = w;
        for (const c of rows) {
          if (c.running_job_id && !w[c.id]) {
            next = { ...next, [c.id]: { jobId: c.running_job_id, since: c.last_run_at, reused: false, progress: 0, status: 'running' } };
          }
        }
        return next;
      });
    } catch (e) { if (alive.current) { setErr(errMsg(e)); toast(errMsg(e), 'err'); } }
  }, [ws]);

  useEffect(() => {
    alive.current = true;
    setOrigin(window.location.origin);
    (async () => {
      let lv = -1;
      try { const me = await getMe(); lv = Math.max(-1, ...me.roles.map((r) => LEVEL[r] ?? -1)); }
      catch (e) { if (alive.current) { setMeErr(errMsg(e)); toast(errMsg(e), 'err'); } return; }
      if (!alive.current) return;
      setMeErr(''); setLevel(lv);
      if (lv < LEVEL.editor) return;
      load();
      try { const k = await api<Kind[]>('/connectors/kinds'); if (alive.current) setKinds(k); }
      catch (e) { toast(errMsg(e), 'err'); }
    })();
    return () => { alive.current = false; };
  }, [load]);

  // poll every watched connector until its last run changes (the job endpoint adds the progress figure)
  const watching = Object.keys(watch).length > 0;
  useEffect(() => {
    if (!watching) return;
    const stop = startPolling(async () => {
      for (const [id, w] of Object.entries(watchRef.current)) {
        const c = await api<Connector>(`/workspaces/${ws}/connectors/${id}`);
        let job: Job | null = null;
        try { job = await api<Job>(`/workspaces/${ws}/jobs/${w.jobId}`); } catch { /* the connector itself tells when it is over */ }
        if (!alive.current) return;
        setList((xs) => xs ? xs.map((x) => (x.id === id ? c : x)) : xs);
        const ended = c.last_run_at !== w.since && !c.running_job_id;
        const jobOver = !!job && (job.status === 'done' || job.status === 'failed') && !c.running_job_id;
        if (ended || jobOver) {
          setWatch((m) => { const n = { ...m }; delete n[id]; return n; });
          if (c.last_status === 'failed' || (job?.status === 'failed' && !ended)) {
            toast(`${c.name}: the run failed. ${c.last_error || job?.error || ''}`.trim(), 'err');
          } else toast(`${c.name}: ${statsWords(c) || 'run finished'}`, c.last_status === 'partial' ? 'info' : 'ok');
          notifyChanged();
        } else if (job) {
          setWatch((m) => (m[id] ? { ...m, [id]: { ...m[id], progress: job!.progress ?? 0, status: job!.status } } : m));
        }
      }
    }, 1500);
    return stop;
  }, [watching, ws]);

  async function runNow(c: Connector) {
    setBusy(`run:${c.id}`);
    try {
      const r = await post<{ job_id: string; reused: boolean; status: string }>(`/workspaces/${ws}/connectors/${c.id}/run`);
      setWatch((m) => ({ ...m, [c.id]: { jobId: r.job_id, since: c.last_run_at, reused: r.reused, progress: 0, status: r.status } }));
      toast(r.reused ? `${c.name} is already running: showing that run instead of starting a second one` : `${c.name}: run started`,
        r.reused ? 'info' : 'ok');
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function runTest(c: Connector) {
    setBusy(`test:${c.id}`);
    try { setTest({ name: c.name, result: await post<TestResult>(`/workspaces/${ws}/connectors/${c.id}/test`) }); }
    catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  async function toggle(c: Connector) {
    setBusy(`toggle:${c.id}`);
    try {
      const r = await put<Connector>(`/workspaces/${ws}/connectors/${c.id}`, { enabled: !c.enabled });
      setList((xs) => xs ? xs.map((x) => (x.id === c.id ? { ...x, ...r, items: x.items } : x)) : xs);
      toast(`${c.name} ${r.enabled ? 'enabled' : 'disabled'}`);
    } catch (e) { toast(errMsg(e), 'err'); } finally { setBusy(''); }
  }

  function remove(c: Connector) {
    ask(<>Delete the connector <b>{c.name}</b>? It stops bringing data in and its list of items is removed.
      Documents it already brought in <b>stay</b> in the workspace.</>, async () => {
      try {
        const r = await api<{ items: number }>(`/workspaces/${ws}/connectors/${c.id}`, { method: 'DELETE' });
        toast(`Deleted "${c.name}" (${plural(r.items, 'item record')} removed; documents kept)`);
        await load();
      } catch (e) { toast(errMsg(e), 'err'); }
    }, { yes: 'Delete connector', danger: true });
  }

  if (meErr) return <ErrorBox text={`Could not check what you are allowed to do: ${meErr}`} onRetry={() => window.location.reload()} />;
  if (level === null) return <Loading what="Loading connectors" />;
  if (!canUse) {
    return (
      <div>
        <h2 style={{ margin: '0 0 4px' }}>Connectors: bring data in automatically</h2>
        <div className="card empty">Connectors are managed by editors and administrators. Ask an administrator for the editor role
          if you need to set up or run one.</div>
      </div>
    );
  }

  const pushUrl = `${origin}/api/workspaces/${ws}/observations`;
  const example = `curl -X POST '${pushUrl}' \\
  -H 'Authorization: Bearer YOUR_API_TOKEN' \\
  -H 'Content-Type: application/json' \\
  -d '{
    "source": "line-monitor",
    "external_id": "press-7/2026-11-28T10:00",
    "title": "Press 7 vibration",
    "text": "Vibration on press 7 exceeded the limit for 4 minutes.",
    "url": "https://monitor.example/e/1",
    "observed_at": "2026-11-28T10:00:00Z",
    "metadata": {"line": "L2", "severity": 3}
  }'`;

  return (
    <div>
      <h2 style={{ margin: '0 0 4px' }}>Connectors: bring data in automatically</h2>
      <p className="muted small page-intro">A connector reads a website, feed, repository or folder on a schedule and adds what is new or
        changed as documents, exactly as if you had uploaded them. Facts still reach the graph only after review.</p>

      <Section title="Your connectors" help="Each row is one place data comes from. Test checks the connection without bringing anything in; Run now starts a sync right away."
        right={<>
          <button className="ghost small-btn" disabled={!!busy} onClick={load}>Refresh</button>
          {isAdmin && <button disabled={!!busy} onClick={() => setForm({ editing: null })}>Add connector</button>}
        </>}>
        {err && !list ? <ErrorBox text={err} onRetry={load} /> : !list ? <Loading what="Loading connectors" />
          : list.length === 0 ? (
            <div className="empty">No connectors yet.{' '}
              {isAdmin ? 'Press "Add connector" to bring in a website, a news feed, a repository or a shared folder.'
                : 'An administrator can add one.'}</div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              {err && <ErrorBox text={err} onRetry={load} />}
              <table>
                <thead><tr><th>Name</th><th>Type</th><th>Schedule</th><th>Last run</th><th>Enabled</th><th>Actions</th></tr></thead>
                <tbody>
                  {list.map((c) => {
                    const w = watch[c.id];
                    const st = STATUS[c.last_status];
                    const kindLabel = c.kind === 'push' ? 'Push API source' : kinds.find((k) => k.kind === c.kind)?.label ?? c.kind;
                    const isPush = c.kind === 'push';
                    return (
                      <tr key={c.id}>
                        <td><b>{c.name}</b><div className="muted small">{plural(c.items ?? 0, 'active item')}</div></td>
                        <td><span className="cls">{kindLabel}</span></td>
                        <td>{isPush ? <span className="muted">When data is sent</span> : scheduleWords(c.schedule_minutes)}</td>
                        <td style={{ minWidth: 260 }}>
                          {w ? (
                            <div className="live-cell" role="status">
                              <div className="progress slim"><div style={{ width: `${Math.max(5, Math.min(100, Math.round((w.progress || 0) * 100)))}%` }} /></div>
                              <div className="small"><StatusPill status={w.status === 'queued' ? 'queued' : 'running'}
                                text={w.status === 'queued' ? 'waiting to start' : 'running'} />
                                {w.reused && <span className="muted"> a run was already in progress</span>}</div>
                            </div>
                          ) : (
                            <>
                              {st ? <StatusPill status={st[0]} text={st[1]} /> : <span className="pill">never ran</span>}
                              {c.last_run_at && <span className="muted small"> {when(c.last_run_at)}</span>}
                              {statsWords(c) && <div className="muted small">{statsWords(c)}</div>}
                              {c.last_error && <div className="err-small">{c.last_error}</div>}
                              {c.last_stats?.hint && !c.last_error.includes(c.last_stats.hint) && <div className="hint">{c.last_stats.hint}</div>}
                              {!!c.last_stats?.errors?.length && (
                                <details className="small"><summary>{plural(c.last_stats.errors.length, 'item')} could not be read</summary>
                                  <ul style={{ margin: '4px 0', paddingLeft: 18 }}>{c.last_stats.errors.map((x, i) => <li key={i}>{x}</li>)}</ul>
                                </details>
                              )}
                            </>
                          )}
                        </td>
                        <td>
                          {isAdmin ? (
                            <label className="small" style={{ whiteSpace: 'nowrap' }}>
                              <input type="checkbox" checked={c.enabled} disabled={!!busy} aria-label={`${c.name} enabled`}
                                onChange={() => toggle(c)} />{c.enabled ? 'on' : 'off'}</label>
                          ) : <span className={`pill ${c.enabled ? 'done' : ''}`}>{c.enabled ? 'on' : 'off'}</span>}
                        </td>
                        <td className="row-actions">
                          <div className="row wrap" style={{ margin: 0 }}>
                            {!isPush && <button className="ghost small-btn" disabled={!!busy} onClick={() => runTest(c)}
                              aria-label={`Test ${c.name}`}>{busy === `test:${c.id}` ? 'Testing…' : 'Test'}</button>}
                            {!isPush && <button className="small-btn" disabled={!!busy || !!w || !c.enabled}
                              title={c.enabled ? '' : 'Enable the connector first'} onClick={() => runNow(c)}
                              aria-label={`Run ${c.name} now`}>{busy === `run:${c.id}` ? 'Starting…' : w ? 'Running…' : 'Run now'}</button>}
                            <button className="ghost small-btn" disabled={!!busy} onClick={() => setItemsOf(c)}
                              aria-label={`Items of ${c.name}`}>Items</button>
                            {isAdmin && <button className="ghost small-btn" disabled={!!busy || !!w} onClick={() => setForm({ editing: c })}
                              aria-label={`Edit ${c.name}`}>Edit</button>}
                            {isAdmin && <button className="ghost small-btn" disabled={!!busy || !!w} onClick={() => remove(c)}
                              aria-label={`Delete ${c.name}`}>Delete</button>}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        {!isAdmin && <p className="hint">Only administrators can add, change or delete connectors. You can test and run them.</p>}
      </Section>

      <Section title="Push API" help="Other systems (monitoring, machines, your own scripts) can send short text observations here themselves. Each sender shows up in the list above as a Push API source.">
        <h4>Address <span className="hint">(send a POST request with JSON)</span></h4>
        <CopyBox label="Push API URL" text={pushUrl} />
        <h4>Example request</h4>
        <CopyBox label="example push request" pre text={example} />
        <p className="hint">Only <code>source</code> and <code>text</code> are required. Sending the same observation again changes nothing, so
          retries are safe. Send up to 500 at once as <code>{'{"items": [ … ]}'}</code>. Add <code>?extract=false</code> to store the text
          without looking for facts. The token must belong to an editor.</p>
      </Section>

      <Section title="Supported file types" help="Connectors accept the same kinds of files as an upload. Anything else is skipped and reported as failed for that item.">
        <table className="tbl">
          <tbody>
            {FILE_TYPES.map(([label, exts]) => <tr key={label}><th style={{ whiteSpace: 'nowrap' }}>{label}</th><td className="mono">{exts}</td></tr>)}
          </tbody>
        </table>
        <p className="hint">Scanned PDFs and images need the text-recognition (OCR) service, and audio needs the transcription service; your
          platform team switches those on. Old <code>.doc</code> and <code>.ppt</code> files are not read: save them as docx / pptx or PDF.
          Web pages and feed entries are stored as text.</p>
      </Section>

      {form && <ConnectorForm ws={ws} kinds={kinds} editing={form.editing} onClose={() => setForm(null)}
        onSaved={() => { setForm(null); load(); }} />}
      {itemsOf && <ItemsDrawer ws={ws} connector={itemsOf} onClose={() => setItemsOf(null)} />}
      {test && (
        <Modal title={`Test of ${test.name}`} onClose={() => setTest(null)}>
          {test.result.ok ? (
            <>
              <p><span className="pill done">connection works</span>{' '}
                {test.result.items.length ? `First ${plural(test.result.items.length, 'item')} found (nothing was brought in):` : 'Nothing was brought in.'}</p>
              {test.result.hint && <p className="warn">{test.result.hint}</p>}
            </>
          ) : (
            <>
              <p><span className="pill failed">did not work</span></p>
              <div className="error" role="alert">{test.result.error || 'The source could not be read.'}</div>
              {test.result.hint && <p><b>What to try:</b> {test.result.hint}</p>}
            </>
          )}
          {test.result.items.length > 0 && (
            <table className="tbl">
              <thead><tr><th>Title</th><th>Link</th><th>Size</th></tr></thead>
              <tbody>
                {test.result.items.slice(0, 3).map((it) => (
                  <tr key={it.external_id}>
                    <td style={{ wordBreak: 'break-word' }}>{it.title || it.filename || it.external_id}</td>
                    <td>{safeUrl(it.url) ? <a href={it.url} target="_blank" rel="noopener noreferrer">open ↗</a> : <span className="muted">—</span>}</td>
                    <td className="small">{it.error ? <span className="err-small">{it.error}</span> : it.bytes != null ? size(it.bytes) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <div className="row"><div className="spacer" /><button onClick={() => setTest(null)}>Close</button></div>
        </Modal>
      )}
      {dialog}
    </div>
  );
}

// docs/features/formats.md, "What is accepted"
const FILE_TYPES: [string, string][] = [
  ['PDF', '.pdf'],
  ['Word', '.docx .docm .dotx .odt'],
  ['PowerPoint', '.pptx .pptm .ppsx .odp'],
  ['Spreadsheets', '.xlsx .xlsm .xltx .ods .xls'],
  ['Tables as text', '.csv .tsv .tab'],
  ['Text', '.txt .md .markdown .log .text .rst .yaml .yml'],
  ['Web pages', '.html .htm'],
  ['JSON', '.json .jsonl .ndjson'],
  ['E-mail', '.eml'],
  ['Images (need OCR)', '.png .jpg .jpeg .tif .tiff .webp .gif .bmp'],
  ['Audio (needs transcription)', '.mp3 .wav .m4a .ogg .flac .webm .mp4 .mpga'],
  ['DITA / archives', '.dita .ditamap .bookmap .xml .zip'],
];
