'use client';

// Small building blocks shared by the admin console tabs.

import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from '@/components/Toast';

/** Card section with a title and a one-line plain-language explanation. */
export function Section({ title, help, children, right }: { title: string; help?: React.ReactNode; children: React.ReactNode;
  right?: React.ReactNode }) {
  return (
    <section className="card">
      <div className="toolbar" style={{ marginBottom: 4 }}><h3 style={{ margin: 0 }}>{title}</h3><div className="spacer" />{right}</div>
      {help && <p className="hint" style={{ marginTop: 0 }}>{help}</p>}
      {children}
    </section>
  );
}

const PILL: Record<string, string> = { done: 'done', ok: 'done', failed: 'failed', error: 'failed', fail: 'failed',
  warn: 'warn', running: 'running', queued: 'queued', todo: '' };
const PILL_TEXT: Record<string, string> = { done: 'done', ok: 'ok', todo: 'to do', warn: 'needs attention', error: 'problem',
  fail: 'failed' };
export function StatusPill({ status, text }: { status: string; text?: string }) {
  return <span className={`pill ${PILL[status] ?? ''}`}>{text ?? PILL_TEXT[status] ?? status}</span>;
}

export function Loading({ what = 'Loading' }: { what?: string }) {
  return <div className="thinking"><span /><span /><span />{what}…</div>;
}

export function ErrorBox({ text, onRetry }: { text: string; onRetry?: () => void }) {
  return (
    <div className="error row"><span>{text}</span><div className="spacer" />
      {onRetry && <button className="ghost small-btn" onClick={onRetry}>Try again</button>}</div>
  );
}

/** Horizontal fill bar 0..1 */
export function FillBar({ value, label }: { value: number; label?: string }) {
  const v = Math.max(0, Math.min(1, value || 0));
  const color = v >= 0.9 ? 'var(--ok)' : v >= 0.3 ? 'var(--warn)' : 'var(--danger)';
  return (
    <span className="fill" title={label}>
      <span className="track"><i style={{ width: `${v * 100}%`, background: color }} /></span>
      <span className="small">{Math.round(v * 100)}%</span>
    </span>
  );
}

/** Accessible modal: Escape closes, focus moves inside on open and back on close. */
export function Modal({ title, onClose, children, role = 'dialog' }: { title: string; onClose: () => void;
  children: React.ReactNode; role?: 'dialog' | 'alertdialog' }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    const first = box.current?.querySelector<HTMLElement>('input, select, textarea, button:not(.modal-x)');
    (first ?? box.current)?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => { window.removeEventListener('keydown', onKey); prev?.focus?.(); };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div className="modal-back" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="card modal" role={role} aria-modal="true" aria-label={title} ref={box} tabIndex={-1}>
        <div className="toolbar"><h3 style={{ margin: 0 }}>{title}</h3><div className="spacer" />
          <button className="ghost small-btn modal-x" aria-label="Close" onClick={onClose}>✕</button></div>
        {children}
      </div>
    </div>
  );
}

/** In-page confirmation (never window.confirm). `ask(text, action)` opens it; render `dialog` somewhere. */
export function useConfirm() {
  const [state, setState] = useState<{ text: React.ReactNode; yes: string; danger: boolean; run: () => Promise<void> | void } | null>(null);
  const [busy, setBusy] = useState(false);
  const ask = useCallback((text: React.ReactNode, run: () => Promise<void> | void, opts: { yes?: string; danger?: boolean } = {}) => {
    setState({ text, run, yes: opts.yes ?? 'Yes, continue', danger: opts.danger ?? false });
  }, []);
  const close = () => { if (!busy) setState(null); };
  const dialog = state ? (
    <Modal title="Please confirm" role="alertdialog" onClose={close}>
      <div style={{ margin: '8px 0 14px' }}>{state.text}</div>
      <div className="row">
        <div className="spacer" />
        <button className="ghost" onClick={close} disabled={busy}>Cancel</button>
        <button className={state.danger ? 'danger' : ''} disabled={busy} onClick={async () => {
          setBusy(true);
          try { await state.run(); } finally { setBusy(false); setState(null); }
        }}>{busy ? 'Working…' : state.yes}</button>
      </div>
    </Modal>
  ) : null;
  return { ask, dialog };
}

export async function copyText(text: string) {
  try { await navigator.clipboard.writeText(text); toast('Copied'); }
  catch { toast('Could not copy automatically: select the text and copy it', 'err'); }
}

export function CopyBox({ text, label, pre = false }: { text: string; label: string; pre?: boolean }) {
  return (
    <div className="copy-box">
      {pre ? <pre className="prompt-pre" aria-label={label}>{text}</pre> : <code aria-label={label}>{text || '—'}</code>}
      <button className="ghost small-btn" disabled={!text} onClick={() => copyText(text)} aria-label={`Copy ${label}`}>Copy</button>
    </div>
  );
}

/** Field picker: a dropdown when the index's field list is known, otherwise a text box. */
export function FieldPick({ value, onChange, options, label, allowEmpty = true, emptyText = '(not used)' }: {
  value: string; onChange: (v: string) => void; options: string[]; label: string; allowEmpty?: boolean; emptyText?: string }) {
  if (!options.length) {
    return <input aria-label={label} value={value} placeholder="field name" onChange={(e) => onChange(e.target.value.trim())} />;
  }
  const opts = value && !options.includes(value) ? [value, ...options] : options;
  return (
    <select aria-label={label} value={value} onChange={(e) => onChange(e.target.value)}>
      {allowEmpty && <option value="">{emptyText}</option>}
      {opts.map((o) => <option key={o} value={o}>{o}{options.includes(o) ? '' : ' (not in index)'}</option>)}
    </select>
  );
}
