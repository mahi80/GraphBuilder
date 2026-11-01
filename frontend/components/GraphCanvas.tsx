'use client';

import { useEffect, useRef } from 'react';
import type { Core } from 'cytoscape';
import { GEdge, GNode, VIEW_COLORS } from '@/lib/api';

const PALETTE = ['#2563eb', '#16a34a', '#d97706', '#db2777', '#0891b2', '#7c3aed', '#65a30d', '#ea580c', '#475569', '#be123c'];

function colorFor(cls: string) {
  let h = 0;
  for (let i = 0; i < cls.length; i++) h = (h * 31 + cls.charCodeAt(i)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

type Props = {
  nodes: GNode[];
  edges: GEdge[];
  highlight?: string[];
  onSelectNode?: (n: GNode) => void;
  onSelectEdge?: (e: GEdge) => void;
  onExpand?: (n: GNode) => void;
  fitSignal?: number;
};

export default function GraphCanvas({ nodes, edges, highlight = [], onSelectNode, onSelectEdge, onExpand, fitSignal = 0 }: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const cyRef = useRef<Core | null>(null);
  const handlers = useRef({ onSelectNode, onSelectEdge, onExpand });
  handlers.current = { onSelectNode, onSelectEdge, onExpand };

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const cytoscape = (await import('cytoscape')).default;
      if (cancelled || !ref.current) return;
      const cy = cytoscape({
        container: ref.current,
        wheelSensitivity: 0.25,
        minZoom: 0.15,
        maxZoom: 1.6,   // small graphs must not be blown up to fill the canvas
        style: [
          { selector: 'node', style: {
            'background-color': 'data(color)', label: 'data(label)', color: '#0f172a', 'font-size': 10,
            'text-valign': 'bottom', 'text-margin-y': 4, width: 22, height: 22,
            'text-wrap': 'ellipsis', 'text-max-width': '120px',
          } },
          { selector: '.faded', style: { opacity: 0.15 } },
          { selector: 'node.hl', style: { 'border-width': 4, 'border-color': '#facc15', width: 30, height: 30 } },
          { selector: 'node:selected', style: { 'border-width': 3, 'border-color': '#0f172a' } },
          { selector: 'edge', style: {
            width: 1.6, 'line-color': 'data(color)', 'target-arrow-color': 'data(color)', 'target-arrow-shape': 'triangle',
            'curve-style': 'bezier', label: 'data(label)', 'font-size': 8, color: '#475569', 'text-rotation': 'autorotate',
            'text-background-color': '#fff', 'text-background-opacity': 0.8, 'text-background-padding': '1px',
          } },
        ],
      });
      cy.on('tap', 'node', (evt) => handlers.current.onSelectNode?.(evt.target.data('raw')));
      cy.on('tap', 'edge', (evt) => handlers.current.onSelectEdge?.(evt.target.data('raw')));
      cy.on('dbltap', 'node', (evt) => handlers.current.onExpand?.(evt.target.data('raw')));
      cy.on('mouseover', 'node', (evt) => {
        const nb = evt.target.closedNeighborhood();
        cy.elements().not(nb).addClass('faded');
      });
      cy.on('mouseout', 'node', () => cy.elements().removeClass('faded'));
      cyRef.current = cy;
      sync();
    })();
    return () => { cancelled = true; cyRef.current?.destroy(); cyRef.current = null; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function sync() {
    const cy = cyRef.current;
    if (!cy) return;
    const ids = new Set(nodes.map((n) => n.id));
    const want = new Set([...ids, ...edges.filter((e) => ids.has(e.source) && ids.has(e.target)).map((e) => e.id)]);
    cy.elements().forEach((el) => { if (!want.has(el.id())) el.remove(); });
    const added: string[] = [];
    for (const n of nodes) {
      if (cy.getElementById(n.id).empty()) {
        cy.add({ group: 'nodes', data: { id: n.id, label: n.name, color: colorFor(n.class_name), raw: n } });
        added.push(n.id);
      } else cy.getElementById(n.id).data('raw', n);
    }
    for (const e of edges) {
      if (!ids.has(e.source) || !ids.has(e.target) || !cy.getElementById(e.id).empty()) continue;
      cy.add({ group: 'edges', data: { id: e.id, source: e.source, target: e.target, label: e.relation, color: VIEW_COLORS[e.view] ?? '#94a3b8', raw: e } });
    }
    cy.nodes().removeClass('hl');
    highlight.forEach((h) => cy.getElementById(h).addClass('hl'));
    if (added.length) {
      const n = cy.nodes().length;
      // small graphs read best on a circle; larger ones use a force-directed layout
      const layout = cy.layout((n <= 12
        ? { name: 'circle', fit: true, padding: 70, radius: 70 + n * 22, animate: false }
        : { name: 'cose', animate: false, randomize: true, fit: true, padding: 60,
            nodeRepulsion: () => 120000, idealEdgeLength: () => 140, nodeOverlap: 40, gravity: 0.25, numIter: 1500 }) as any);
      layout.run();
      if (cy.zoom() > 1.6) cy.zoom(1.6);
      cy.center();
    }
  }

  useEffect(sync, [nodes, edges, highlight]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (fitSignal) cyRef.current?.animate({ fit: { eles: cyRef.current.elements(), padding: 30 } } as any, { duration: 300 }); }, [fitSignal]);

  return <div ref={ref} className="graph-canvas" />;
}
