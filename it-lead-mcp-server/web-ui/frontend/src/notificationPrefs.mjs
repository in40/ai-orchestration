// Bell notification preferences: dismiss / read state persisted in
// localStorage, plus the pure "what should actually be shown" filters.
//
// Kept out of the JSX on purpose (task requirement: unit-testable module):
//   * stable ids so state survives reloads (task_id + event/type + ts);
//   * notifications about tasks in junk terminal statuses (cancelled,
//     superseded) are never shown;
//   * anything older than MAX_AGE_DAYS disappears automatically (frontend
//     filter by ts - no backend migration);
//   * the nightly retro digest is shown once per calendar day: its id
//     carries the day, so a dismissed digest comes back tomorrow.
//
// Nothing here deletes backend data: dismiss/read are purely local views.

export const STORAGE_KEY = 'bell-prefs-v1';

// Task statuses whose artifact/completion notifications are junk.
export const JUNK_STATUSES = ['cancelled', 'superseded'];

// Notifications older than this many days are auto-hidden.
export const MAX_AGE_DAYS = 7;

const DAY_MS = 24 * 60 * 60 * 1000;

// Backend timestamps are a mess of units: seconds (float), milliseconds or
// ISO strings depending on the producer. Normalise to ms, null if unusable.
export function normalizeTs(ts) {
  if (ts == null || ts === '') return null;
  if (typeof ts === 'string') {
    const p = Date.parse(ts);
    return Number.isNaN(p) ? null : p;
  }
  const n = Number(ts);
  if (!Number.isFinite(n)) return null;
  // values below ~1e11 are epoch seconds (that cutoff is year 5138 in ms)
  return n < 1e11 ? n * 1000 : n;
}

// Stable identity of a notification across polls and reloads.
// Entries that already carry a backend id (artifact notes: task_id+sha) keep
// it; everything else falls back to task_id|event/type|ts.
export function notificationId(entry) {
  if (!entry || typeof entry !== 'object') return '';
  if (entry.id != null && entry.id !== '') return String(entry.id);
  const event = entry.event || entry.type || 'note';
  const ts = entry.ts != null ? entry.ts
    : entry.created_at != null ? entry.created_at : '';
  return `${entry.task_id ?? ''}|${event}|${ts}`;
}

export function emptyPrefs() {
  return { read: [], dismissed: [] };
}

export function loadPrefs(storage) {
  const store = storage
    || (typeof window !== 'undefined' ? window.localStorage : null);
  if (!store) return emptyPrefs();
  try {
    const raw = store.getItem(STORAGE_KEY);
    if (!raw) return emptyPrefs();
    const p = JSON.parse(raw);
    return {
      read: Array.isArray(p?.read) ? p.read.map(String) : [],
      dismissed: Array.isArray(p?.dismissed) ? p.dismissed.map(String) : [],
    };
  } catch (e) {
    return emptyPrefs(); // corrupt/foreign payload -> start clean
  }
}

export function savePrefs(prefs, storage) {
  const store = storage
    || (typeof window !== 'undefined' ? window.localStorage : null);
  if (!store) return false;
  try {
    store.setItem(STORAGE_KEY, JSON.stringify({
      read: prefs.read || [], dismissed: prefs.dismissed || [],
    }));
    return true;
  } catch (e) {
    return false; // private mode / quota: state stays in memory only
  }
}

export function isDismissed(prefs, id) {
  return !!prefs && (prefs.dismissed || []).includes(String(id));
}

export function isRead(prefs, id) {
  return !!prefs && (prefs.read || []).includes(String(id));
}

export function dismissEntry(prefs, id) {
  const s = String(id);
  return {
    read: [...new Set([...(prefs.read || []), s])], // hidden = also read
    dismissed: [...new Set([...(prefs.dismissed || []), s])],
  };
}

export function markRead(prefs, id) {
  const s = String(id);
  return { ...prefs, read: [...new Set([...(prefs.read || []), s])] };
}

export function markAllRead(prefs, entries) {
  const ids = entries.map(notificationId).filter(Boolean);
  return { ...prefs, read: [...new Set([...(prefs.read || []), ...ids])] };
}

// True when the entry belongs to a task in a junk terminal status.
// Entries without a task_id (retro digest, global proposals) are never junk;
// unknown status (task list not loaded yet) is not junk either - hiding on
// missing data would flash items in and out.
export function isJunkEntry(entry, statusById) {
  const tid = entry && entry.task_id;
  if (!tid || !statusById) return false;
  const st = statusById[String(tid)];
  return !!st && JUNK_STATUSES.includes(String(st));
}

export function isStale(entry, nowMs, maxAgeMs = MAX_AGE_DAYS * DAY_MS) {
  const t = normalizeTs(entry && (entry.ts != null ? entry.ts : entry.created_at));
  if (t == null) return false; // no timestamp -> keep (backend decides)
  return nowMs - t > maxAgeMs;
}

// The single filter every bell section goes through: drop dismissed entries,
// junk-status tasks and stale ones. `now` is injectable for tests.
export function visibleNotifications(entries, { prefs, statusById, now } = {}) {
  const p = prefs || emptyPrefs();
  const t = now == null ? Date.now() : now;
  return (entries || []).filter(e => {
    const id = notificationId(e);
    if (!id) return true;
    if (isDismissed(p, id)) return false;
    if (isJunkEntry(e, statusById)) return false;
    if (isStale(e, t)) return false;
    return true;
  });
}

export function countUnread(prefs, entries) {
  return (entries || [])
    .filter(e => !isRead(prefs, notificationId(e))).length;
}

// Calendar day (YYYY-MM-DD) of a digest timestamp; null when unusable.
export function digestDayKey(ts) {
  const t = normalizeTs(ts);
  return t == null ? null : new Date(t).toISOString().slice(0, 10);
}

// Digest id is per-day: "read/dismiss today" hides today's digest, tomorrow's
// report gets a fresh id and shows up again.
export function digestId(ts) {
  const day = digestDayKey(ts);
  return day == null ? 'retro-digest' : `retro-digest:${day}`;
}
