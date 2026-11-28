// Unit tests for the API client: JSON / text bodies, error details, sign-in redirect on 401
import assert from 'node:assert/strict';
import { afterEach, beforeEach, describe, it } from 'node:test';
import { api, post, put, setToken } from '../lib/api.ts';

type Call = { url: string; init: RequestInit };
const calls: Call[] = [];
const g = globalThis as unknown as { fetch: unknown; window?: unknown };

function respond(status: number, body: unknown, type = 'application/json') {
  g.fetch = async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return new Response(typeof body === 'string' ? body : JSON.stringify(body), { status, headers: { 'content-type': type } });
  };
}

describe('api()', () => {
  let store: Record<string, string>;
  beforeEach(() => {
    calls.length = 0;
    store = {};
    g.window = {
      location: { pathname: '/admin', search: '?tab=runs', href: '' },
      localStorage: { getItem: (k: string) => store[k] ?? null, setItem: (k: string, v: string) => { store[k] = v; },
                      removeItem: (k: string) => { delete store[k]; } },
    };
  });
  afterEach(() => { delete g.window; });

  it('returns JSON and sends JSON bodies under /api', async () => {
    respond(200, { ok: true });
    assert.deepEqual(await post('/rag/sync', { source: 'x' }), { ok: true });
    assert.equal(calls[0].url, '/api/rag/sync');
    assert.equal(new Headers(calls[0].init.headers).get('Content-Type'), 'application/json');
    assert.equal(calls[0].init.body, '{"source":"x"}');
  });

  it('returns text bodies', async () => {
    respond(200, 'a: 1', 'text/yaml');
    assert.equal(await api('/admin/rag/config/yaml'), 'a: 1');
  });

  it('adds the bearer token when one is stored', async () => {
    setToken('t0k');
    respond(200, {});
    await put('/x', { a: 1 });
    assert.equal(new Headers(calls[0].init.headers).get('Authorization'), 'Bearer t0k');
    setToken('');
    assert.equal(store.gb_token, undefined);
  });

  it('turns error details into readable messages', async () => {
    respond(422, { detail: 'invalid catalog: indexes.0: missing' });
    await assert.rejects(post('/admin/rag/config', {}), /invalid catalog/);
    respond(400, { detail: [{ loc: ['body'], msg: 'bad' }] });
    await assert.rejects(api('/x'), /"msg":"bad"/);
    respond(500, 'internal error', 'text/plain');
    await assert.rejects(api('/x'), /internal error/);
  });

  it('sends the user to sign in on 401 and comes back to the same page', async () => {
    respond(401, { detail: 'not signed in' });
    await assert.rejects(api('/admin/setup'), /Please sign in/);
    const loc = (g.window as { location: { href: string } }).location;
    assert.equal(loc.href, '/login?next=%2Fadmin%3Ftab%3Druns');
  });

  it('does not redirect for auth endpoints', async () => {
    respond(401, { detail: 'wrong password' });
    await assert.rejects(post('/auth/login', {}), /wrong password/);
  });
});
