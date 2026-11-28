// Types for the admin console (contract: docs/admin-api.md) plus small pure helpers.

export type FieldMap = {
  id: string; text: string; parent: string; url: string; title: string; breadcrumb: string | string[];
  product: string; version: string; [k: string]: unknown;
};
export type MetaEntity = { field: string; class: string; scope?: string; [k: string]: unknown };
export type MetaTopic = { id: string; name: string; type: string; [k: string]: unknown };
export type MetaRelation = { from: string; relation: string; to: string; [k: string]: unknown };
export type ContentRules = { when: string; [k: string]: unknown };
export type MetadataMap = {
  entities: MetaEntity[]; topic: MetaTopic | null; relations: MetaRelation[]; content: ContentRules | null;
  [k: string]: unknown;
};
export type SourceDef = {
  index: string; name: string; product: string; version: string; workspace: string; endpoint: string; filter: string;
  vector_field: string; semantic_config: string; enabled: boolean; metadata?: MetadataMap | null;
  fields?: FieldMap | null; [k: string]: unknown;
};
export type SourcesFile = {
  endpoint: string; api_key_env: string; fields: FieldMap; order_by: string | null; metadata: MetadataMap | null;
  seed_tiers: string[][]; indexes: SourceDef[]; [k: string]: unknown;
};
export type ConfigResp = { source: 'db' | 'file' | 'none'; version: number; updated_at: string; updated_by: string;
  config: SourcesFile };
export type ConfigVersion = { version: number; created_at: string; created_by: string; note: string; indexes: number | string[] };

export type IndexField = { name: string; type: string; key: boolean; retrievable: boolean; filterable: boolean;
  sortable: boolean; facetable: boolean; searchable: boolean; dimensions: number | null };
export type TestResult = { ok: boolean; auth: string; count: number | null; fields: IndexField[]; vector_fields: string[];
  semantic_configs: string[]; warnings: string[]; error: string; hint: string };

export type RagSource = { name: string; kind: string; workspace: string; product: string; version: string; enabled: boolean;
  chunks: number };
export type Workspace = { id: string; name: string };

export type JobStats = { seen?: number; new_chunks?: number; changed?: number; gone?: number; metadata_entities?: number;
  metadata_relations?: number; content_entities?: number; xrefs_resolved?: number };
export type AdminJob = { id: string; kind: string; status: string; progress: number; workspace: string; source: string;
  attempts: number; error: string; created_at: string; updated_at: string; stats: JobStats | null };

export const TABS = [
  ['setup', 'Setup'], ['connections', 'Connections'], ['mapping', 'Mapping'], ['checks', 'Checks'], ['runs', 'Runs'],
  ['evaluate', 'Evaluate'], ['schedule', 'Schedule & ADF'], ['settings', 'Settings'],
] as const;
export type TabId = typeof TABS[number][0];
export const isTab = (t: string): t is TabId => TABS.some(([id]) => id === t);
export const tabLabel = (t: string) => TABS.find(([id]) => id === t)?.[1] ?? t;

/** Displayed / API name of an index entry (name defaults to the index name). */
export const srcName = (x: Pick<SourceDef, 'name' | 'index'> & Record<string, unknown>) =>
  x.name || x.index || String(x.opensearch_index || '') || String(x.jsonl || '').split('/').pop()?.replace(/\.jsonl?$/, '') || '';

export const fmt = (n: number | null | undefined) => n == null ? '—'
  : n >= 1e9 ? `${(n / 1e9).toFixed(1)} B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)} k` : `${n}`;
export const pct = (v: number | null | undefined, digits = 0) => v == null ? '—' : `${(v * 100).toFixed(digits)}%`;
export const when = (iso: string | null | undefined) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
};

export function download(filename: string, text: string, type = 'text/plain') {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement('a');
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const pad = (n: number) => String(n).padStart(2, '0');
const DOW = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

/**
 * Cron (UTC, as Azure Container Apps jobs use) -> plain words in IST, e.g. "30 20 * * *" -> "every day at 02:00 IST
 * (20:30 UTC)". Handles daily, hourly, every-N-hours and single-weekday patterns; anything else returns null.
 */
export function cronToWords(cron: string): string | null {
  const p = cron.trim().split(/\s+/);
  if (p.length !== 5) return null;
  const [mi, hr, dom, mon, dow] = p;
  if (!/^\d+$/.test(mi) || dom !== '*' || mon !== '*') return null;
  const m = Number(mi);
  if (m > 59) return null;
  if (hr === '*' && dow === '*') return `every hour, at ${pad(m)} minutes past the hour UTC (${pad((m + 30) % 60)} past in IST)`;
  const every = hr.match(/^\*\/(\d+)$/);
  if (every && dow === '*') return `every ${every[1]} hours, at ${pad(m)} minutes past the hour (UTC)`;
  if (!/^\d+$/.test(hr) || Number(hr) > 23) return null;
  const utc = Number(hr) * 60 + m;
  const ist = utc + 330;
  const istTime = `${pad(Math.floor((ist % 1440) / 60))}:${pad(ist % 60)}`;
  const utcTime = `${pad(Number(hr))}:${pad(m)}`;
  if (dow === '*') return `every day at ${istTime} IST (${utcTime} UTC)`;
  if (/^[0-7]$/.test(dow)) {
    const d = Number(dow) % 7;
    const istDay = DOW[(d + (ist >= 1440 ? 1 : 0)) % 7];
    return `every ${istDay} at ${istTime} IST (${DOW[d]} ${utcTime} UTC)`;
  }
  return null;
}

export function deepClone<T>(v: T): T {
  return JSON.parse(JSON.stringify(v)) as T;
}

/** Read `class`/`from` even if the backend ever returns the Python attribute names. */
export function normMeta(m: MetadataMap | null | undefined): MetadataMap | null {
  if (!m) return null;
  return {
    ...m,
    entities: (m.entities ?? []).map((e) => {
      const { class_, ...rest } = e as MetaEntity & { class_?: string };
      return { ...rest, class: e.class ?? class_ ?? '' };
    }),
    relations: (m.relations ?? []).map((r) => {
      const { from_, ...rest } = r as MetaRelation & { from_?: string };
      return { ...rest, from: r.from ?? from_ ?? '' };
    }),
    topic: m.topic ?? null,
    content: m.content ?? null,
  };
}
