// Unit tests for shared UI helpers (node:test; run: npm test, coverage: npm run test:coverage)
import assert from 'node:assert/strict';
import { afterEach, describe, it, mock } from 'node:test';
import { errMsg, safeNextPath, startPolling } from '../lib/util.ts';

describe('errMsg', () => {
  it('drops the "Error: " prefix', () => assert.equal(errMsg(new Error('boom')), 'boom'));
  it('stringifies anything else', () => {
    assert.equal(errMsg('plain'), 'plain');
    assert.equal(errMsg(42), '42');
  });
});

describe('safeNextPath (no open redirects after sign-in)', () => {
  for (const ok of ['/', '/w/plm/review', '/admin#runs', '/w/x?tab=1']) it(`allows ${ok}`, () => assert.equal(safeNextPath(ok), ok));
  for (const bad of ['//evil.com', '/\\evil.com', 'https://evil.com', 'evil', '', null, undefined]) {
    it(`refuses ${String(bad)}`, () => assert.equal(safeNextPath(bad as string | null | undefined), '/'));
  }
});

describe('startPolling', () => {
  afterEach(() => mock.timers.reset());

  it('backs off on errors, resets on success and stops cleanly', async () => {
    mock.timers.enable({ apis: ['setTimeout'] });
    const delays: number[] = [];
    let calls = 0;
    let fail = true;
    let last = Date.now();
    const fn = async () => {
      calls += 1;
      delays.push(Date.now() - last);
      if (fail) throw new Error('down');
    };
    const flush = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };
    const tick = async (ms: number) => { last = Date.now(); mock.timers.tick(ms); await flush(); };
    const stop = startPolling(fn, 100, 400);
    await tick(100);                    // 1st call fails -> next in 200
    await tick(200);                    // 2nd call fails -> next in 400
    await tick(400);                    // 3rd call fails -> capped at 400
    fail = false;
    await tick(400);                    // 4th succeeds -> back to 100
    await tick(100);                    // 5th
    assert.equal(calls, 5);
    stop();
    await tick(1000);
    assert.equal(calls, 5, 'no calls after stop()');
  });

  it('skips ticks while the tab is hidden', async () => {
    mock.timers.enable({ apis: ['setTimeout'] });
    const g = globalThis as unknown as { document?: { hidden: boolean } };
    g.document = { hidden: true };
    let calls = 0;
    const stop = startPolling(async () => { calls += 1; }, 50);
    mock.timers.tick(50); await Promise.resolve();
    mock.timers.tick(50); await Promise.resolve();
    assert.equal(calls, 0);
    g.document.hidden = false;
    mock.timers.tick(50); await Promise.resolve(); await Promise.resolve();
    assert.equal(calls, 1);
    stop();
    delete g.document;
  });
});
