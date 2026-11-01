'use client';

import { useEffect, useRef, useState } from 'react';
import { colorFor } from '@/lib/colors';

export type SNode = { id: string; label: string; cls: string; size?: number };
export type SEdge = { id: string; source: string; target: string; label?: string; size?: number; color?: string };

type Props = {
  nodes: SNode[];
  edges: SEdge[];
  /** overview: few nodes, edge labels, quick synchronous layout. large: WebGL for 10k–100k nodes, layout in a worker. */
  variant: 'overview' | 'large';
  onClickNode?: (id: string) => void;
  focus?: string | null;
};

/**
 * WebGL graph canvas (sigma.js + graphology). Only ids, labels and classes live here; properties load on click.
 * Nodes start clustered by class, then ForceAtlas2 runs in a Web Worker so the page stays responsive.
 */
export default function SigmaCanvas({ nodes, edges, variant, onClickNode, focus }: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const api = useRef<{ focus: (id: string) => void } | null>(null);
  const click = useRef(onClickNode);
  click.current = onClickNode;
  const [status, setStatus] = useState('');

  useEffect(() => {
    let dead = false;
    let cleanup = () => {};
    (async () => {
      const [{ default: Graph }, { default: Sigma }, fa2mod, { default: FA2Worker }] = await Promise.all([
        import('graphology'), import('sigma'), import('graphology-layout-forceatlas2'),
        import('graphology-layout-forceatlas2/worker')]);
      if (dead || !ref.current) return;
      const fa2 = fa2mod.default;
      const g = new Graph({ multi: true, type: 'directed' });

      // seed positions: one ring slot per class, its nodes in a disk sized by the class's share (layout converges
      // much faster than from random, and the class structure is readable even before it finishes)
      const counts = new Map<string, number>();
      nodes.forEach((n) => counts.set(n.cls, (counts.get(n.cls) ?? 0) + 1));
      const classes = [...counts.keys()];
      const big = variant === 'large';
      const R = big ? Math.sqrt(nodes.length) * 6 + 50 : 100;
      const centre = new Map(classes.map((c, i) => [c, [Math.cos((2 * Math.PI * i) / classes.length) * R,
        Math.sin((2 * Math.PI * i) / classes.length) * R]]));
      for (const n of nodes) {
        if (g.hasNode(n.id)) continue;
        const [cx, cy] = centre.get(n.cls) ?? [0, 0];
        const rad = big ? Math.sqrt(counts.get(n.cls) ?? 1) * 2.2 : 20;
        const a = Math.random() * 2 * Math.PI, r = Math.sqrt(Math.random()) * rad;
        g.addNode(n.id, { label: n.label, cls: n.cls, color: colorFor(n.cls), size: n.size ?? (big ? 2 : 8),
          x: cx + Math.cos(a) * r, y: cy + Math.sin(a) * r });
      }
      for (const e of edges) {
        if (g.hasNode(e.source) && g.hasNode(e.target)) {
          g.addDirectedEdgeWithKey(e.id, e.source, e.target, { label: e.label, size: e.size ?? (big ? 0.5 : 1.5),
            color: e.color ?? (big ? '#cbd5e1' : '#94a3b8'), type: big ? 'line' : 'arrow' });
        }
      }
      if (big) {   // degree-scaled sizes so hubs stand out
        g.forEachNode((id, a) => g.setNodeAttribute(id, 'size', Math.min(2 + Math.sqrt(g.degree(id)), 14) || a.size));
      }

      let hovered: string | null = null;
      let neigh = new Set<string>();
      const renderer = new Sigma(g, ref.current, {
        renderEdgeLabels: !big,
        labelRenderedSizeThreshold: big ? 9 : 0,
        labelDensity: big ? 0.07 : 1,
        defaultEdgeType: big ? 'line' : 'arrow',
        zIndex: true,
        nodeReducer: (id, a) => (hovered && id !== hovered && !neigh.has(id)
          ? { ...a, color: '#e5e7eb', label: '', zIndex: 0 } : { ...a, zIndex: 1 }),
        edgeReducer: (id, a) => (hovered && !g.extremities(id).includes(hovered) ? { ...a, hidden: true } : a),
      });
      renderer.on('enterNode', ({ node }) => { hovered = node; neigh = new Set(g.neighbors(node)); renderer.refresh(); });
      renderer.on('leaveNode', () => { hovered = null; neigh = new Set(); renderer.refresh(); });
      renderer.on('clickNode', ({ node }) => click.current?.(node));
      api.current = {
        focus: (id) => {
          if (!g.hasNode(id)) return;
          const pos = renderer.getNodeDisplayData(id);
          if (pos) renderer.getCamera().animate({ x: pos.x, y: pos.y, ratio: 0.35 }, { duration: 500 });
          hovered = id; neigh = new Set(g.neighbors(id)); renderer.refresh();
        },
      };

      let worker: { start: () => void; stop: () => void; kill: () => void } | null = null;
      let timer: ReturnType<typeof setTimeout> | undefined;
      const settings = { ...fa2.inferSettings(g), barnesHutOptimize: g.order > 2000, adjustSizes: !big,
        ...(big ? { slowDown: 2, gravity: 0.5 } : {}) };
      if (!big || g.order < 300) {
        fa2.assign(g, { iterations: 300, settings });
        renderer.refresh();
        renderer.getCamera().setState({ ratio: 1.25 });         // breathing room so edge nodes and labels aren't clipped
      } else {
        worker = new FA2Worker(g, { settings });
        worker.start();
        const ms = Math.min(2000 + g.order / 4, 15000);       // ~2s small, capped at 15s for 50k+
        setStatus(`laying out ${g.order.toLocaleString()} nodes…`);
        timer = setTimeout(() => { worker?.stop(); if (!dead) setStatus(''); }, ms);
      }
      cleanup = () => { clearTimeout(timer); worker?.kill(); renderer.kill(); api.current = null; };
      if (dead) cleanup();
    })();
    return () => { dead = true; cleanup(); };
  }, [nodes, edges, variant]);

  useEffect(() => { if (focus) api.current?.focus(focus); }, [focus]);

  return (
    <>
      <div ref={ref} className="graph-canvas sigma" />
      {status && <div className="canvas-status">{status}</div>}
    </>
  );
}
