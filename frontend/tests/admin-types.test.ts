// Unit tests for the admin console's pure helpers (formatting, cron in plain words, catalog normalisation)
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { cronToWords, deepClone, fmt, isTab, normMeta, pct, srcName, tabLabel, when } from '../app/admin/types.ts';

describe('cronToWords: the nightly schedule in plain words (UTC cron -> IST)', () => {
  it('daily', () => assert.equal(cronToWords('30 20 * * *'), 'every day at 02:00 IST (20:30 UTC)'));
  it('daily, same day', () => assert.equal(cronToWords('0 3 * * *'), 'every day at 08:30 IST (03:00 UTC)'));
  it('hourly', () => assert.match(cronToWords('15 * * * *') ?? '', /every hour, at 15 minutes/));
  it('every N hours', () => assert.equal(cronToWords('0 */4 * * *'), 'every 4 hours, at 00 minutes past the hour (UTC)'));
  it('weekday rolls over to the next day in IST', () =>
    assert.equal(cronToWords('30 20 * * 0'), 'every Monday at 02:00 IST (Sunday 20:30 UTC)'));
  it('weekday, same day', () => assert.equal(cronToWords('0 3 * * 5'), 'every Friday at 08:30 IST (Friday 03:00 UTC)'));
  for (const raw of ['', 'bad', '0 0 1 * *', '* * * * *', '60 1 * * *', '0 25 * * *', '0 1 * * 1-5', '0 1-3 * * *']) {
    it(`unknown pattern "${raw}" -> null (shown raw)`, () => assert.equal(cronToWords(raw), null));
  }
});

describe('formatting', () => {
  it('fmt', () => {
    assert.equal(fmt(null), '—');
    assert.equal(fmt(999), '999');
    assert.equal(fmt(1500), '1.5 k');
    assert.equal(fmt(2_500_000), '2.5 M');
    assert.equal(fmt(3_000_000_000), '3.0 B');
  });
  it('pct', () => {
    assert.equal(pct(undefined), '—');
    assert.equal(pct(0.5), '50%');
    assert.equal(pct(0.1234, 1), '12.3%');
  });
  it('when', () => {
    assert.equal(when(null), '—');
    assert.equal(when('not a date'), 'not a date');
    assert.notEqual(when('2026-11-03T04:00:00Z'), '—');
  });
});

describe('catalog helpers', () => {
  it('srcName: name, else index, else file stem', () => {
    assert.equal(srcName({ name: 'pl', index: 'techdocs' }), 'pl');
    assert.equal(srcName({ name: '', index: 'techdocs-pl-2612' }), 'techdocs-pl-2612');
    assert.equal(srcName({ name: '', index: '', jsonl: '/data/exports/cad-2412.jsonl' }), 'cad-2412');
    assert.equal(srcName({ name: '', index: '', opensearch_index: 'os-idx' }), 'os-idx');
  });
  it('tabs', () => {
    assert.ok(isTab('runs'));
    assert.ok(!isTab('nope'));
    assert.equal(tabLabel('nope'), 'nope');
    assert.notEqual(tabLabel('schedule'), 'schedule');
  });
  it('deepClone copies', () => {
    const a = { x: [1, { y: 2 }] };
    const b = deepClone(a);
    assert.deepEqual(a, b);
    assert.notEqual(a.x, b.x);
  });
  it('normMeta accepts Python attribute names and fills defaults', () => {
    assert.equal(normMeta(null), null);
    const m = normMeta({ entities: [{ field: 'a', class_: 'A' }], relations: [{ from_: 'topic', relation: 'r', to: 'a' }] } as never);
    assert.deepEqual(m?.entities[0], { field: 'a', class: 'A' });
    assert.equal(m?.relations[0].from, 'topic');
    assert.equal(m?.topic, null);
    assert.equal(m?.content, null);
  });
});
