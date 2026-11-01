const PALETTE = ['#2563eb', '#16a34a', '#d97706', '#db2777', '#0891b2', '#7c3aed', '#65a30d', '#ea580c', '#475569', '#be123c'];

/** Stable colour per class name, shared by the Cytoscape and sigma.js canvases. */
export function colorFor(cls: string) {
  let h = 0;
  for (let i = 0; i < cls.length; i++) h = (h * 31 + cls.charCodeAt(i)) >>> 0;
  return PALETTE[h % PALETTE.length];
}
