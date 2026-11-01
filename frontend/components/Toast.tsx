'use client';

import { useEffect, useState } from 'react';

type Toast = { id: number; text: string; kind: 'ok' | 'err' | 'info' };
let seq = 0;

/** Fire-and-forget notification from anywhere: toast('Approved 12 facts'). */
export function toast(text: string, kind: Toast['kind'] = 'ok') {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('gb-toast', { detail: { text, kind } }));
}

export function Toaster() {
  const [items, setItems] = useState<Toast[]>([]);
  useEffect(() => {
    const on = (e: Event) => {
      const { text, kind } = (e as CustomEvent).detail;
      const id = ++seq;
      setItems((xs) => [...xs.slice(-3), { id, text, kind }]);
      setTimeout(() => setItems((xs) => xs.filter((x) => x.id !== id)), kind === 'err' ? 6000 : 3000);
    };
    window.addEventListener('gb-toast', on);
    return () => window.removeEventListener('gb-toast', on);
  }, []);
  return (
    <div className="toaster" aria-live="polite">
      {items.map((t) => <div key={t.id} className={`toast ${t.kind}`}>{t.kind === 'ok' ? '✓ ' : t.kind === 'err' ? '⚠ ' : ''}{t.text}</div>)}
    </div>
  );
}
