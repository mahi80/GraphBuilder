'use client';

import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useEffect, useState } from 'react';
import UserMenu from '@/components/UserMenu';
import AdminLink from './admin/AdminLink';
import { api, post } from '@/lib/api';
import { errMsg } from '@/lib/util';

export default function Home() {
  const router = useRouter();
  const [list, setList] = useState<{ id: string; name: string; created_at: string }[]>([]);
  const [seeds, setSeeds] = useState<string[]>([]);
  const [id, setId] = useState('');
  const [name, setName] = useState('');
  const [seed, setSeed] = useState('bfsi');
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);

  async function load() {
    try {
      setList(await api('/workspaces'));
      setSeeds(await api('/seeds'));
      setError('');
    } catch (e) { setError(errMsg(e)); }
  }
  useEffect(() => { load(); }, []);

  async function create(e: React.FormEvent) {
    e.preventDefault();
    if (creating) return;
    setCreating(true);
    try {
      await post('/workspaces', { id, name: name || id, seed: seed || null });
      router.push(`/w/${id}/ingest`);
    } catch (err) { setError(errMsg(err)); setCreating(false); }
  }

  return (
    <div className="home">
      <div className="row"><h1>⬢ OntologyBuilder</h1><div className="spacer" /><AdminLink className="button ghost" /><UserMenu dark={false} /></div>
      <p className="muted">Governed knowledge graphs from documents — LLM extraction, human review, Amazon Neptune.</p>
      {error && <div className="error">{error}</div>}
      <section className="card">
        <h3>Workspaces</h3>
        {list.length === 0 && <p className="muted">None yet.</p>}
        <ul className="ws-list">
          {list.map((w) => (
            <li key={w.id}><Link href={`/w/${w.id}/ingest`}>{w.name}</Link> <span className="muted">{w.id}</span></li>
          ))}
        </ul>
      </section>
      <form className="card" onSubmit={create}>
        <h3>New workspace</h3>
        <div className="row">
          <input aria-label="Workspace id" placeholder="id (e.g. kyc-pilot)" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} required />
          <input aria-label="Display name" placeholder="display name" value={name} onChange={(e) => setName(e.target.value)} />
          <select aria-label="Seed ontology" value={seed} onChange={(e) => setSeed(e.target.value)}>
            <option value="">empty ontology</option>
            {seeds.map((s) => <option key={s} value={s}>seed: {s}</option>)}
          </select>
          <button type="submit" disabled={creating}>{creating ? 'Creating…' : 'Create'}</button>
        </div>
      </form>
    </div>
  );
}
