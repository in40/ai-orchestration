// Unit tests for the bell preference helpers (node --test).
// Run: node --test src/notificationPrefs.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  STORAGE_KEY, JUNK_STATUSES, MAX_AGE_DAYS,
  notificationId, normalizeTs, loadPrefs, savePrefs,
  isDismissed, isRead, dismissEntry, markRead, markAllRead,
  isJunkEntry, isStale, visibleNotifications, countUnread,
  digestDayKey, digestId, emptyPrefs,
} from './notificationPrefs.mjs';

const DAY = 24 * 60 * 60 * 1000;
const NOW = Date.UTC(2026, 10, 10, 12); // fixed clock for deterministic filters

// minimal localStorage stand-in
const memStorage = (init = {}) => {
  const m = new Map(Object.entries(init));
  return {
    getItem: k => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: k => m.delete(k),
    dump: () => Object.fromEntries(m),
  };
};

const note = (id, extra = {}) => ({
  task_id: 'task-1', id, type: 'notify_done', text: 'APK готов',
  created_at: NOW / 1000, ...extra,
});

test('notificationId: backend id wins, else task|event|ts', () => {
  assert.equal(notificationId(note('n-1')), 'n-1');
  assert.equal(
    notificationId({ task_id: 't9', event: 'qa_gate_failed', ts: 100 }),
    't9|qa_gate_failed|100');
  assert.equal(notificationId({ task_id: 't9', type: 'notify_done' }), 't9|notify_done|');
  assert.equal(notificationId(null), '');
});

test('normalizeTs: seconds, ms and ISO all become ms', () => {
  assert.equal(normalizeTs(1700000000), 1700000000000);
  assert.equal(normalizeTs(1700000000123), 1700000000123);
  assert.equal(normalizeTs('2026-11-10T12:00:00Z'), NOW);
  assert.equal(normalizeTs(null), null);
  assert.equal(normalizeTs('not-a-date'), null);
});

test('loadPrefs/savePrefs roundtrip under STORAGE_KEY', () => {
  const s = memStorage();
  assert.deepEqual(loadPrefs(s), emptyPrefs());
  savePrefs({ read: ['a'], dismissed: ['b'] }, s);
  assert.equal(s.dump()[STORAGE_KEY], '{"read":["a"],"dismissed":["b"]}');
  assert.deepEqual(loadPrefs(s), { read: ['a'], dismissed: ['b'] });
});

test('loadPrefs survives corrupt payloads', () => {
  assert.deepEqual(loadPrefs(memStorage({ [STORAGE_KEY]: '{oops' })), emptyPrefs());
  assert.deepEqual(loadPrefs(memStorage({ [STORAGE_KEY]: '{"read":"x"}' })), emptyPrefs());
  assert.deepEqual(loadPrefs({ getItem() { throw new Error('blocked'); } }), emptyPrefs());
});

test('dismissEntry hides and counts as read; markRead keeps visibility', () => {
  const p = dismissEntry(emptyPrefs(), 'n-1');
  assert.ok(isDismissed(p, 'n-1'));
  assert.ok(isRead(p, 'n-1'), 'dismissed must not stay unread');
  assert.ok(!isDismissed(p, 'n-2'));
  const r = markRead(emptyPrefs(), 'n-2');
  assert.ok(isRead(r, 'n-2'));
  assert.ok(!isDismissed(r, 'n-2'), 'read-only entry stays visible');
});

test('markAllRead marks every entry and is idempotent', () => {
  const entries = [note('n-1'), note('n-2'), { task_id: 't', event: 'x', ts: 1 }];
  const p = markAllRead(markAllRead(emptyPrefs(), entries), entries);
  assert.equal(p.read.length, 3);
  assert.equal(countUnread(p, entries), 0);
  assert.equal(countUnread(emptyPrefs(), entries), 3);
});

test('isJunkEntry: cancelled/superseded tasks are junk, unknown is not', () => {
  const byId = { 'task-1': 'cancelled', 'task-2': 'superseded', 'task-3': 'done' };
  assert.deepEqual(JUNK_STATUSES, ['cancelled', 'superseded']);
  assert.ok(isJunkEntry(note('n-1'), byId));
  assert.ok(isJunkEntry(note('n-1', { task_id: 'task-2' }), byId));
  assert.ok(!isJunkEntry(note('n-1', { task_id: 'task-3' }), byId));
  assert.ok(!isJunkEntry(note('n-1', { task_id: 'task-9' }), byId), 'unknown status kept');
  assert.ok(!isJunkEntry({ digest: 'x', ts: 1 }, byId), 'no task_id -> kept');
  assert.ok(!isJunkEntry(note('n-1'), null), 'status map not loaded yet -> kept');
});

test('isStale: older than MAX_AGE_DAYS disappears, fresh stays', () => {
  assert.equal(MAX_AGE_DAYS, 7);
  assert.ok(isStale(note('old', { created_at: (NOW - 8 * DAY) / 1000 }), NOW));
  assert.ok(!isStale(note('fresh', { created_at: (NOW - 6 * DAY) / 1000 }), NOW));
  assert.ok(!isStale({ task_id: 't', id: 'x' }, NOW), 'no ts -> not stale');
});

test('visibleNotifications combines dismiss + junk + age filters', () => {
  const entries = [
    note('keep'),
    note('dismissed'),
    note('cancelled-task', { task_id: 'task-c' }),
    note('ancient', { created_at: (NOW - 30 * DAY) / 1000 }),
  ];
  const prefs = dismissEntry(emptyPrefs(), 'dismissed');
  const statusById = { 'task-1': 'done', 'task-c': 'cancelled' };
  const vis = visibleNotifications(entries, { prefs, statusById, now: NOW });
  assert.deepEqual(vis.map(n => n.id), ['keep']);
  assert.deepEqual(visibleNotifications(null, { prefs }), []);
});

test('countUnread counts only visible unread entries', () => {
  const entries = [note('n-1'), note('n-2')];
  const readOne = markRead(emptyPrefs(), 'n-1');
  assert.equal(countUnread(readOne, entries), 1);
  assert.equal(countUnread(readOne, []), 0);
});

test('digestId is per calendar day: dismissed today, back tomorrow', () => {
  const today = NOW;
  const tomorrow = NOW + DAY;
  assert.equal(digestDayKey(today), '2026-11-10');
  assert.equal(digestId(today), 'retro-digest:2026-11-10');
  assert.equal(digestId(tomorrow), 'retro-digest:2026-11-11');
  const p = dismissEntry(emptyPrefs(), digestId(today));
  assert.ok(isDismissed(p, digestId(today)), "today's digest stays hidden");
  assert.ok(!isDismissed(p, digestId(tomorrow)), "tomorrow's digest is new");
  assert.equal(digestDayKey(null), null);
  assert.equal(digestId(null), 'retro-digest');
});

test('badge math: read and dismissed entries drop out of the count', () => {
  const entries = [note('n-1'), note('n-2'), note('n-3')];
  let prefs = emptyPrefs();
  assert.equal(countUnread(prefs, visibleNotifications(entries, { prefs, now: NOW })), 3);
  prefs = markRead(prefs, 'n-1');
  assert.equal(countUnread(prefs, visibleNotifications(entries, { prefs, now: NOW })), 2);
  prefs = dismissEntry(prefs, 'n-2');
  const vis = visibleNotifications(entries, { prefs, now: NOW });
  assert.equal(vis.length, 2, 'dismissed leaves the list');
  assert.equal(countUnread(prefs, vis), 1);
});
