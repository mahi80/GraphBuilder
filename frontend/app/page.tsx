'use client';

import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useEffect, useState } from 'react';
import { api, post, setToken } from '@/lib/api';

export default function Home() {
  const router = useRouter();
  const [list, setList] = useState<{ id: string; name: string; created_at: string }[]>([]);
  const [seeds, setSeeds] = useState<string[]>([]);
  const [id, setId] = useState('');
  const [name, setName] = useState('');
  const [seed, setSeed] = useState('bfsi');
  const [error, setError] = useState('');

  async function load() {
    try {
      setList(await api('/workspaces'));
      setSeeds(await api('/seeds'));
      setError('');
    } catch (e) { setError(String(e)); }
  }
  useEffect(() => { load(); }, []);

  async function create(e: React.FormEvent) {
    e.preventDefault();
    try {
      await post('/workspaces', { id, name: name || id, seed: seed || null });
      router.push(`/w/${id}/ingest`);
    } catch (err) { setError(String(err)); }
  }

  return (
    <div className="home">
      <h1>⬢ GraphBuilder</h1>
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
          <input placeholder="id (e.g. kyc-pilot)" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} required />
          <input placeholder="display name" value={name} onChange={(e) => setName(e.target.value)} />
          <select value={seed} onChange={(e) => setSeed(e.target.value)}>
            <option value="">empty ontology</option>
            {seeds.map((s) => <option key={s} value={s}>seed: {s}</option>)}
          </select>
          <button type="submit">Create</button>
        </div>
      </form>
      <button className="ghost" onClick={() => { setToken(prompt('OIDC access token (empty to clear):') ?? ''); load(); }}>
        🔑 Set auth token
      </button>
    </div>
  );
}
