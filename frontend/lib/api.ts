// Typed client for the OntologyBuilder REST API (proxied through Next.js at /api).

export type Source = { candidate_id: string; document_id: string; evidence: string; confidence: number; approved_by: string };
export type GNode = { id: string; class_name: string; name: string; properties: Record<string, unknown>; aliases: string[]; sources: Source[] };
export type GEdge = { id: string; source: string; target: string; relation: string; view: string; confidence: number; sources: Source[] };
export type Subgraph = { nodes: GNode[]; edges: GEdge[]; result_ids: string[] };
export type PropertyDef = { name: string; datatype: string; required: boolean; description: string; iri?: string | null };
export type ClassDef = { name: string; description: string; parent: string | null; properties: PropertyDef[]; label?: string; aliases?: string[]; iri?: string | null };
export type RelationDef = { name: string; domain: string; range: string; description: string; view: string; label?: string; aliases?: string[]; iri?: string | null };
export type Ontology = { name: string; namespace: string; description: string; classes: ClassDef[]; relations: RelationDef[] };
export type Candidate = {
  id: string; kind: 'entity' | 'relation'; status: string; payload: any; errors: string[]; confidence: number;
  evidence: string; evidence_verified: boolean; document_id: string | null; entity_id: string | null;
  resolved_existing: boolean; reviewer: string; context?: { text: string; page: number | null };
};
export type Job = { id: string; kind: string; status: string; progress: number; result: any; error: string; created_at: string;
  params?: Record<string, any> };
export type Fact = { id: string; text: string; element_id: string; sources: Source[] };
export type Stats = {
  graph: { nodes: number; edges: number; by_class: Record<string, number> };
  candidates: Record<string, number>; documents: number;
  ontology: { version: number; classes: number; relations: number };
};

function token(): string | null {
  try { return window.localStorage.getItem('gb_token'); } catch { return null; }
}

export function setToken(t: string) {
  try { t ? window.localStorage.setItem('gb_token', t) : window.localStorage.removeItem('gb_token'); } catch { /* unavailable */ }
}

export async function api<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const t = token();
  if (t) headers.set('Authorization', `Bearer ${t}`);
  if (init.body && !(init.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  const r = await fetch(`/api${path}`, { ...init, headers, cache: 'no-store', credentials: 'same-origin' });
  if (r.status === 401 && typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')
      && !path.startsWith('/auth/')) {
    // session missing/expired -> sign in, then come back here
    window.location.href = `/login?next=${encodeURIComponent(window.location.pathname + window.location.search)}`;
    throw new Error('Please sign in');
  }
  const ct = r.headers.get('content-type') ?? '';
  const raw = r.status === 204 ? '' : await r.text();
  let body: any = raw;
  if (raw && ct.includes('json')) { try { body = JSON.parse(raw); } catch { body = raw; } }
  if (!r.ok) {
    const detail = typeof body === 'object' && body?.detail ? body.detail : body;
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return body as T;
}

export const post = <T = any>(path: string, data?: unknown) =>
  api<T>(path, { method: 'POST', body: data === undefined ? undefined : JSON.stringify(data) });
export const put = <T = any>(path: string, data: unknown) => api<T>(path, { method: 'PUT', body: JSON.stringify(data) });
export const patch = <T = any>(path: string, data: unknown) => api<T>(path, { method: 'PATCH', body: JSON.stringify(data) });

export const VIEW_COLORS: Record<string, string> = {
  semantic: '#7c3aed', temporal: '#0284c7', causal: '#dc2626', entity: '#64748b',
};

/** Tell the workspace shell (stats, stepper, badges) to refresh now. */
export function notifyChanged() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('gb-changed'));
}

export const SAMPLE_TEXT = `HDFC Bank Ltd is a private sector bank headquartered in Mumbai. HDFC Bank is regulated by the Reserve Bank of India (RBI).

HDFC Bank offers the Regalia Credit Card, a premium card product.

The RBI issued the Master Direction on Credit Cards on 2022-04-21. This direction applies to HDFC Bank.`;

export type Me = { user: string; roles: string[]; mode: string };
export const getMe = () => api<Me>('/auth/me');
export async function logout() {
  try { await post('/auth/logout'); } finally { window.location.href = '/login'; }
}
