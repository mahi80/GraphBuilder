// Small shared UI helpers.

/** Human-readable message from anything thrown (no "Error: " prefix). */
export function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** Only allow same-origin relative paths as post-login redirect targets. */
export function safeNextPath(next: string | null | undefined): string {
  if (!next || !next.startsWith('/') || next.startsWith('//') || next.startsWith('/\\')) return '/';
  return next;
}

/**
 * Background poll: runs `fn` every `baseMs`, skips ticks while the tab is hidden,
 * doubles the interval on errors (up to `maxMs`) and resets it on success. Returns a stop function.
 */
export function startPolling(fn: () => Promise<unknown>, baseMs: number, maxMs = 60000): () => void {
  let delay = baseMs;
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const schedule = () => { if (!stopped) timer = setTimeout(tick, delay); };
  const tick = async () => {
    if (stopped) return;
    if (typeof document !== 'undefined' && document.hidden) { schedule(); return; }
    try { await fn(); delay = baseMs; } catch { delay = Math.min(delay * 2, maxMs); }
    schedule();
  };
  schedule();
  return () => { stopped = true; clearTimeout(timer); };
}
