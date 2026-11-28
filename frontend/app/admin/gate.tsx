'use client';

// Regression gate on catalog saves: the backend re-runs the saved question set against the change.
// warn mode: the save happens and we report a failed check; block mode: 409, the admin may "Save anyway" (force).
import { toast } from '@/components/Toast';
import { errMsg } from '@/lib/util';
import { pct } from './types';

export type GateResult = {
  pass: boolean | null; reasons?: string[]; skipped?: string; error?: string; questions?: number;
  before?: { parent_recall: number; silent_error: number }; after?: { parent_recall: number; silent_error: number };
  lost?: { question: string }[]; gained?: { question: string }[];
} | null | undefined;

export const withForce = (path: string, force: boolean) => force ? `${path}${path.includes('?') ? '&' : '?'}force=true` : path;

export function blockedBy(e: unknown): { message: string; gate: GateResult } | null {
  const m = errMsg(e);
  if (!m.startsWith('{')) return null;
  try {
    const o = JSON.parse(m) as { message?: string; gate?: GateResult };
    return o.gate ? { message: o.message ?? 'Blocked by the regression check', gate: o.gate } : null;
  } catch { return null; }
}

export function GateDetails({ gate }: { gate: GateResult }) {
  if (!gate) return null;
  return (
    <div className="small">
      {gate.reasons?.length ? <ul>{gate.reasons.map((r) => <li key={r}>{r}</li>)}</ul> : null}
      {gate.before && gate.after && (
        <p className="muted">Topic recall {pct(gate.before.parent_recall, 1)} → {pct(gate.after.parent_recall, 1)} ·
          silent errors {pct(gate.before.silent_error, 1)} → {pct(gate.after.silent_error, 1)} ({gate.questions} questions)</p>)}
      {gate.lost?.length ? <><b>No longer found:</b><ul>{gate.lost.slice(0, 5).map((x) => <li key={x.question}>{x.question}</li>)}</ul></> : null}
    </div>
  );
}

/** Tell the admin what the check said after a save that went through. */
export function reportGate(gate: GateResult) {
  if (!gate) return;
  if (gate.pass === false) toast(`Saved, but the regression check failed: ${(gate.reasons ?? []).join('; ')}`, 'err');
  else if (gate.error) toast(gate.error, 'err');
  else if (gate.pass) toast(`Regression check passed (${gate.questions} questions)`);
}

type Ask = (text: React.ReactNode, run: () => Promise<void> | void, opts?: { yes?: string; danger?: boolean }) => void;

/** Run a catalog save; when the gate blocks it, show why and offer "Save anyway". */
export async function gatedSave<T extends { version: number; gate?: GateResult }>(
  call: (force: boolean) => Promise<T>, ask: Ask, done: (r: T) => Promise<void> | void,
): Promise<void> {
  try {
    const r = await call(false);
    reportGate(r.gate);
    await done(r);
  } catch (e) {
    const b = blockedBy(e);
    if (!b) throw e;
    ask(<><p>{b.message}</p><GateDetails gate={b.gate} /></>, async () => {
      try { const r = await call(true); await done(r); toast(`Saved anyway (version ${r.version}); recorded in the audit log`); }
      catch (e2) { toast(errMsg(e2), 'err'); }
    }, { yes: 'Save anyway', danger: true });
  }
}
