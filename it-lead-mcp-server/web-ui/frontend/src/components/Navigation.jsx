import React, { useState, useEffect, useCallback, useRef } from 'react';
import {
  AppBar, Toolbar, Typography, Button, Box, Container,
  IconButton, Badge, Menu, MenuItem, Link as MuiLink, Tooltip,
  Dialog, DialogTitle, DialogContent, DialogActions, TextField,
  Checkbox, FormControlLabel, Chip, FormControl, InputLabel, Select
} from '@mui/material';
import {
  NotificationsNone as BellIcon, ContentCopy as CopyIcon,
  Close as DismissIcon, DoneAll as ReadAllIcon,
} from '@mui/icons-material';
import { Link, useLocation } from 'react-router-dom';
import axios from 'axios';
import {
  loadPrefs, savePrefs, notificationId, isDismissed, dismissEntry,
  markAllRead, visibleNotifications, countUnread, digestId,
} from '../notificationPrefs.mjs';

// Requestor bell: the pipeline pauses with status awaiting_input when the
// planner/QA lack critical details; pending questions come from IT Lead.
const ClarificationBell = () => {
  const [items, setItems] = useState([]);
  const [notes, setNotes] = useState([]); // notify_done pages (artifact ready)
  const [envs, setEnvs] = useState([]);   // env_proposal pages (product env)
  const [envEdit, setEnvEdit] = useState({}); // proposal id -> 'VAR=значение'
  const [digest, setDigest] = useState(null);
  const [proposals, setProposals] = useState([]);
  const [selffix, setSelffix] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const seenAlerts = useRef(null);
  const [sfDiff, setSfDiff] = useState({});
  const [fixDialog, setFixDialog] = useState(false);
  const [fixText, setFixText] = useState('');
  const [fixArea, setFixArea] = useState('web-ui-frontend');
  const [fixBusy, setFixBusy] = useState(false);
  const seenProposals = useRef(null);
  const seenDigest = useRef(null);
  const seenSelffix = useRef(null);
  const [anchor, setAnchor] = useState(null);
  const bellRef = useRef(null);
  const [answering, setAnswering] = useState(null);
  const [draft, setDraft] = useState({});
  const [flags, setFlags] = useState({});
  const [busy, setBusy] = useState(false);
  const seenIds = useRef(new Set());
  const seenNotes = useRef(null);
  const primed = useRef(false);
  // local view state: which notifications the operator read/dismissed
  // (localStorage, survives reloads) and the task statuses used to drop
  // junk (cancelled/superseded) entries from the list.
  const [prefs, setPrefs] = useState(() => loadPrefs());
  const [statusById, setStatusById] = useState({});

  // short two-tone chirp via WebAudio (no audio assets needed)
  const beep = () => {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      const ctx = new Ctx();
      if (ctx.state === 'suspended') return; // needs a prior user gesture
      [880, 1245].forEach((f, i) => {
        const o = ctx.createOscillator(), g = ctx.createGain();
        o.connect(g); g.connect(ctx.destination);
        o.frequency.value = f; g.gain.value = 0.08;
        o.start(ctx.currentTime + i * 0.18); o.stop(ctx.currentTime + i * 0.18 + 0.15);
      });
    } catch (e) { /* audio unavailable */ }
  };

  const systemNotify = (fresh) => {
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    const n = new Notification(
      `Пайплайн задаёт вопросы: ${fresh.length}`, {
        body: fresh.map(q => `${q.field}: ${q.question}`).join('\n').slice(0, 300),
        tag: 'clarification',
      });
    n.onclick = () => { window.focus(); window.location.href = '/tasks'; n.close(); };
  };

  const refresh = useCallback(async () => {
    try {
      const r = await axios.get('/api/clarifications/pending');
      setItems(r.data.clarifications || []);
      setNotes(r.data.notifications || []);
      setEnvs(r.data.env_proposals || []);
    } catch (e) { /* backend hiccup: keep the last snapshot */ }
    try {
      const d = await axios.get('/api/retro/latest');
      setDigest(d.data && d.data.digest ? d.data : null);
    } catch (e) { /* ignore */ }
    try {
      const p = await axios.get('/api/retro/proposals');
      setProposals((p.data.proposals || []).filter(x => x.status === 'proposed'));
    } catch (e) { /* ignore */ }
    try {
      const s = await axios.get('/api/selffix');
      setSelffix((s.data.items || []).filter(x => x.status === 'review'));
    } catch (e) { /* ignore */ }
    try {
      const a = await axios.get('/api/pipeline/alerts');
      setAlerts(a.data.alerts || []);
    } catch (e) { /* ignore */ }
    try {
      // task statuses: artifact notes of cancelled/superseded tasks are junk
      const t = await axios.get('/api/tasks');
      const map = {};
      for (const task of (t.data || [])) {
        if (task && task.task_id) map[String(task.task_id)] = String(task.status || '');
      }
      setStatusById(map);
    } catch (e) { /* ignore: unknown status never hides an entry */ }
  }, []);

  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 15000);
    return () => clearInterval(t);
  }, [refresh]);

  // deep link: /?bell=1 opens the bell (a system notification or a doc link
  // can land the operator straight on the decision that is waiting)
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get('bell') === '1'
        && bellRef.current) {
      setAnchor(bellRef.current);
    }
  }, []);

  // system notification for NEW questions while the tab is in the background
  useEffect(() => {
    const fresh = items.filter(i => !seenIds.current.has(i.id));
    items.forEach(i => seenIds.current.add(i.id));
    if (!primed.current) { primed.current = true; return; } // skip load-time backlog
    if (fresh.length && document.hidden) { beep(); systemNotify(fresh); }
  }, [items]);

  // notify_done pages (e.g. «APK готов»): beep once per new page, no answer
  // required - the system notification opens the absolute artifact link
  useEffect(() => {
    const keys = notes.map(n => n.id).sort().join(',');
    if (seenNotes.current === null) { seenNotes.current = keys; return; } // backlog on load
    if (keys !== seenNotes.current) {
      seenNotes.current = keys;
      if (document.hidden && notes.length) {
        beep();
        if ('Notification' in window && Notification.permission === 'granted') {
          const n = new Notification('Пайплайн: артефакт готов', {
            body: notes.map(x => x.text).join('\n').slice(0, 300),
            tag: 'artifact-done' });
          n.onclick = () => { window.focus(); window.location.href = notes[0]?.url || '/tasks'; n.close(); };
        }
      }
    }
  }, [notes]);

  // nightly retro digest: notify once per new report
  useEffect(() => {
    if (!digest || !digest.ts) return;
    if (seenDigest.current === null) { seenDigest.current = digest.ts; return; } // backlog on load
    if (digest.ts !== seenDigest.current) {
      seenDigest.current = digest.ts;
      if (document.hidden) {
        beep();
        if ('Notification' in window && Notification.permission === 'granted') {
          const n = new Notification('Retro: ночной отчёт готов', {
            body: (digest.digest || '').slice(0, 300), tag: 'retro' });
          n.onclick = () => { window.focus(); n.close(); };
        }
      }
    }
  }, [digest]);

  // new improvement proposals -> notify once per set
  useEffect(() => {
    const ids = proposals.map(p => p.id).sort().join(',');
    if (seenProposals.current === null) { seenProposals.current = ids; return; }
    if (ids && ids !== seenProposals.current && document.hidden) {
      seenProposals.current = ids;
      beep();
      if ('Notification' in window && Notification.permission === 'granted') {
        const n = new Notification(`Retro: предложений к рассмотрению: ${proposals.length}`, {
          body: proposals.map(p => `${p.risk} ${p.title}`).join('\n').slice(0, 300),
          tag: 'retro-proposal' });
        n.onclick = () => { window.focus(); n.close(); };
      }
    } else {
      seenProposals.current = ids;
    }
  }, [proposals]);

  // self-fix diffs awaiting review -> notify once per set
  useEffect(() => {
    const ids = selffix.map(p => p.id).sort().join(',');
    if (seenSelffix.current === null) { seenSelffix.current = ids; return; }
    if (ids && ids !== seenSelffix.current && document.hidden) {
      seenSelffix.current = ids;
      beep();
      if ('Notification' in window && Notification.permission === 'granted') {
        const n = new Notification(`Self-fix: диффов ждёт ревью: ${selffix.length}`, {
          body: selffix.map(p => p.diff_stat || p.complaint).join('\n').slice(0, 300),
          tag: 'selffix' });
        n.onclick = () => { window.focus(); n.close(); };
      }
    } else {
      seenSelffix.current = ids;
    }
  }, [selffix]);

  // pipeline incidents -> notify once per new set
  useEffect(() => {
    const keys = alerts.map(a => `${a.task_id}:${a.event}:${a.ts}`).sort().join(',');
    if (seenAlerts.current === null) { seenAlerts.current = keys; return; }
    if (keys && keys !== seenAlerts.current && document.hidden) {
      seenAlerts.current = keys;
      beep();
      if ('Notification' in window && Notification.permission === 'granted') {
        const n = new Notification(`Пайплайн: инциденты: ${alerts.length}`, {
          body: alerts.slice(0, 4).map(a => `${a.event} · ${a.task_id}`).join('\n'),
          tag: 'pipeline-alerts' });
        n.onclick = () => { window.focus(); n.close(); };
      }
    } else {
      seenAlerts.current = keys;
    }
  }, [alerts]);

  const decideSelffix = async (id, action) => {
    try {
      const r = await axios.post(`/api/selffix/${id}/${action}`);
      if (action === 'approve' && r.data && r.data.success === false) {
        alert('Мерж не состоялся: ' + (r.data.error || ''));
      }
      refresh();
    } catch (e) {
      alert('Не удалось: ' + (e.response?.data?.detail || e.message));
    }
  };

  const showSelffixDiff = async (id) => {
    if (sfDiff[id]) { setSfDiff(d => { const n = { ...d }; delete n[id]; return n; }); return; }
    try {
      const r = await axios.get(`/api/selffix/${id}/diff`);
      setSfDiff(d => ({ ...d, [id]: (r.data.diff || '').slice(0, 20000) }));
    } catch (e) { setSfDiff(d => ({ ...d, [id]: 'diff unavailable' })); }
  };

  const fileSelfFix = async () => {
    setFixBusy(true);
    try {
      await axios.post('/api/selffix', { complaint: fixText, area: fixArea });
      setFixDialog(false); setFixText(''); refresh();
    } catch (e) {
      alert('Не удалось: ' + (e.response?.data?.detail || e.message));
    }
    setFixBusy(false);
  };

  const decide = async (id, action) => {
    try {
      await axios.post(`/api/retro/proposals/${id}/${action}`);
      refresh();
    } catch (e) {
      alert('Не удалось: ' + (e.response?.data?.detail || e.message));
    }
  };

  // env_proposal: the pipeline already resolved the values, the operator only
  // decides. 'применить всё' | 'применить, но VAR=другое' | 'отклонить'
  const decideEnv = async (n, answer) => {
    try {
      const r = await axios.post(`/api/tasks/${n.task_id}/env_proposal`,
                                 { id: n.id, answer });
      if (r.data && r.data.success === false) {
        alert('Не применилось: ' + (r.data.error || ''));
      }
      setEnvEdit((d) => { const c = { ...d }; delete c[n.id]; return c; });
      refresh();
    } catch (e) {
      alert('Не удалось: ' + (e.response?.data?.detail || e.message));
    }
  };

  const byTask = {};
  items.forEach(i => { (byTask[i.task_id] = byTask[i.task_id] || []).push(i); });
  const groups = Object.entries(byTask).filter(([, qs]) =>
    qs.some(q => !isDismissed(prefs, notificationId(q))));

  const openAnswer = (tid, qs) => {
    setAnchor(null);
    setAnswering({ task_id: tid, questions: qs });
    setDraft(Object.fromEntries(qs.map(q => [q.field, ''])));
    // V3 auto-detect: runtime-looking fields go to container env;
    // key/token-looking fields are additionally masked from prompts (env-only)
    const ENV_RE = /(URL|ENDPOINT|KEY|TOKEN|SECRET|PORT|HOST|MODEL|PASS)/i;
    const SECRET_RE = /(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)/i;
    setFlags(Object.fromEntries(qs.map(q => [
      q.field, { env: ENV_RE.test(q.field), secret: SECRET_RE.test(q.field) }])));
  };

  const submit = async () => {
    setBusy(true);
    try {
      await axios.post(`/api/tasks/${answering.task_id}/clarify`, {
        answers: draft,
        env_fields: Object.entries(flags).filter(([, f]) => f.env).map(([k]) => k),
        secret_fields: Object.entries(flags).filter(([, f]) => f.secret).map(([k]) => k),
      });
      setAnswering(null);
      refresh();
    } catch (e) {
      alert('Failed to send answers: ' + (e.response?.data?.detail || e.message));
    }
    setBusy(false);
  };

  // clipboard with fallback: the UI is served over plain http on the LAN,
  // where navigator.clipboard is unavailable (non-secure context)
  const copyNoteUrl = (url) => {
    if (!url) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(url); return;
      }
      const ta = document.createElement('textarea');
      ta.value = url; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); document.execCommand('copy');
      document.body.removeChild(ta);
    } catch (e) { /* clipboard unavailable */ }
  };

  // ---- local view state (dismiss / read) ------------------------------------
  // Filters are pure (see notificationPrefs.mjs): dismissed entries, notes of
  // cancelled/superseded tasks and anything older than 7 days never render;
  // the badge counts only unread ones. Backend data is never deleted.
  const visNotes = visibleNotifications(notes, { prefs, statusById });
  const visEnvs = visibleNotifications(envs, { prefs, statusById });
  const visAlerts = visibleNotifications(alerts, { prefs, statusById });
  const visProposals = visibleNotifications(proposals, { prefs, statusById });
  const visSelffix = visibleNotifications(selffix, { prefs, statusById });
  const visItems = visibleNotifications(items, { prefs, statusById });
  const digestVisible = !!digest && !isDismissed(prefs, digestId(digest.ts));
  const visQuestions = groups.flatMap(([, qs]) =>
    qs.filter(q => !isDismissed(prefs, notificationId(q))));

  // everything currently on screen - feeds the badge and «Прочитать все».
  // The digest participates under its per-day id.
  const allVisible = [
    ...(digestVisible ? [{ id: digestId(digest.ts) }] : []),
    ...visAlerts, ...visNotes, ...visEnvs, ...visProposals, ...visSelffix,
    ...visItems, ...visQuestions,
  ];
  const unread = countUnread(prefs, allVisible);

  const applyPrefs = (next) => { setPrefs(next); savePrefs(next); };
  const dismiss = (entry) => applyPrefs(dismissEntry(prefs, notificationId(entry)));
  const markEverythingRead = () => applyPrefs(markAllRead(prefs, allVisible));

  // one cross per entry: hides it locally, backend rows stay untouched
  const DismissButton = ({ entry, title = 'Скрыть уведомление' }) => (
    <Tooltip title={title}>
      <IconButton size="small" aria-label={title} onClick={() => dismiss(entry)}
        sx={{ flex: 'none' }}>
        <DismissIcon fontSize="small" />
      </IconButton>
    </Tooltip>
  );

  return (
    <>
      <LlmStatusWidget />
      <IconButton ref={bellRef} color="inherit" aria-label="clarification requests"
        onClick={(e) => { setAnchor(e.currentTarget); refresh(); }}>
        <Badge badgeContent={unread} color="error">
          <BellIcon />
        </Badge>
      </IconButton>
      <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}
        PaperProps={{ sx: { maxWidth: 460 } }}>
        {/* header: mark everything read in one click */}
        <Box sx={{ px: 2, py: 0.75, display: 'flex', alignItems: 'center',
                   justifyContent: 'space-between', borderBottom: '1px solid',
                   borderColor: 'divider', bgcolor: 'grey.50' }}>
          <Typography variant="caption" color="text.secondary">
            Непрочитанных: {unread}
          </Typography>
          <Button size="small" startIcon={<ReadAllIcon />} onClick={markEverythingRead}
            disabled={!unread} sx={{ fontSize: 12 }}>
            Прочитать все
          </Button>
        </Box>
        {digestVisible && (
          <Box sx={{ px: 2, py: 1, bgcolor: 'grey.100', mb: 0.5,
                    display: 'flex', alignItems: 'flex-start', gap: 0.5 }}>
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="subtitle2" color="primary">
                📋 Retro · {new Date(digest.ts * 1000).toLocaleString('ru-RU')}
              </Typography>
              <Typography variant="body2" sx={{ whiteSpace: 'pre-wrap', fontSize: 12.5 }}>
                {digest.digest}
              </Typography>
            </Box>
            <DismissButton entry={{ id: digestId(digest.ts) }}
              title="Скрыть отчёт (до следующего дня)" />
          </Box>
        )}
        {'Notification' in window && Notification.permission === 'default' && (
          <MenuItem onClick={() => { Notification.requestPermission(); setAnchor(null); }}
            sx={{ whiteSpace: 'normal', color: 'primary.main' }}>
            🔔 Включить системные уведомления (звук + всплывающее окно)
          </MenuItem>
        )}
        {'Notification' in window && Notification.permission === 'denied' && (
          <MenuItem disabled sx={{ whiteSpace: 'normal', fontSize: 12 }}>
            Системные уведомления заблокированы: откройте интерфейс по https://…
            (на http браузер их запрещает всегда) и разрешите их в настройках сайта
          </MenuItem>
        )}
        {visAlerts.length > 0 && (
          <Box sx={{ px: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
            <Typography variant="subtitle2" color="warning.main">
              ⚠️ Инциденты за 48ч: {visAlerts.length}
            </Typography>
            {visAlerts.slice(0, 6).map(a => (
              <Box key={notificationId(a)} sx={{ display: 'flex',
                       alignItems: 'flex-start', gap: 0.5 }}>
                <Typography variant="caption" sx={{ display: 'block', flex: 1,
                                                    color: 'text.secondary' }}>
                  <b>{a.event}</b> · <span style={{ fontFamily: 'monospace' }}>{a.task_id}</span>
                  {a.detail ? ` — ${String(a.detail).slice(0, 90)}` : ''}
                </Typography>
                <DismissButton entry={a} title="Скрыть инцидент" />
              </Box>
            ))}
          </Box>
        )}
        {visNotes.length > 0 && (
          <Box sx={{ px: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
            <Typography variant="subtitle2" color="success.main">
              ✅ Готово: {visNotes.length}
            </Typography>
            {visNotes.slice(0, 6).map(n => (
              <Box key={n.id} sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5, mb: 0.5 }}>
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="body2" sx={{ whiteSpace: 'normal' }}>
                    <MuiLink href={n.url} underline="hover" target="_blank" rel="noopener"
                             sx={{ wordBreak: 'break-all' }}>{n.text}</MuiLink>
                  </Typography>
                  <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace',
                                                       color: 'text.secondary' }}>
                    {n.task_id}
                  </Typography>
                </Box>
                <Tooltip title="Скопировать ссылку">
                  <IconButton size="small" aria-label="Скопировать ссылку"
                              onClick={() => copyNoteUrl(n.url)} sx={{ flex: 'none' }}>
                    <CopyIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
                <DismissButton entry={n} />
              </Box>
            ))}
          </Box>
        )}
        {visEnvs.length > 0 && (
          <Box sx={{ px: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
            <Typography variant="subtitle2" color="primary">
              ⚙️ Переменные продукта: {visEnvs.length}
            </Typography>
            {visEnvs.slice(0, 4).map(n => (
              <Box key={n.id} sx={{ mb: 1.25 }}>
                <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5 }}>
                  <Typography variant="body2" sx={{ flex: 1 }}>
                    <b>{n.product}</b>{' '}
                    <span style={{ fontFamily: 'monospace', fontSize: 11,
                                   color: 'text.secondary' }}>{n.task_id}</span>
                  </Typography>
                  <DismissButton entry={n} title="Скрыть предложение" />
                </Box>
                {(n.lines || []).map((l, i) => (
                  <Typography key={i} variant="caption" sx={{ display: 'block',
                           fontFamily: 'monospace', fontSize: 11.5, whiteSpace: 'normal' }}>
                    {l}
                  </Typography>
                ))}
                <Box sx={{ display: 'flex', gap: 1, mt: 0.5 }}>
                  <Button size="small" variant="contained"
                          onClick={() => decideEnv(n, 'применить всё')}>
                    Применить всё
                  </Button>
                  <Button size="small" onClick={() => decideEnv(n, 'отклонить')}>
                    Отклонить
                  </Button>
                </Box>
                <Box sx={{ display: 'flex', gap: 0.5, mt: 0.5, alignItems: 'center' }}>
                  <TextField size="small" fullWidth placeholder="VAR=другое значение"
                    value={envEdit[n.id] || ''}
                    onChange={e => setEnvEdit(d => ({ ...d, [n.id]: e.target.value }))} />
                  <Button size="small" disabled={!(envEdit[n.id] || '').includes('=')}
                          onClick={() => decideEnv(n, `применить, но ${envEdit[n.id]}`)}>
                    Применить с правкой
                  </Button>
                </Box>
              </Box>
            ))}
          </Box>
        )}
        {groups.length === 0 && visNotes.length === 0 && visEnvs.length === 0
          && visProposals.length === 0 && visSelffix.length === 0
          && visAlerts.length === 0 && !digestVisible &&
          <MenuItem disabled>Нет активных вопросов</MenuItem>}
        <MenuItem onClick={() => { setAnchor(null); setFixDialog(true); }}
          sx={{ color: 'primary.main', fontSize: 13 }}>
          🔧 Заявить проблему платформе (self-fix)
        </MenuItem>
        {visSelffix.map(p => (
          <Box key={p.id} sx={{ px: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
            <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5 }}>
              <Typography variant="subtitle2" sx={{ flex: 1 }}>
                <Chip label="self-fix" size="small" color="secondary"
                  sx={{ mr: 1, height: 20, fontSize: 11 }} />
                {p.area}
              </Typography>
              <DismissButton entry={p} title="Скрыть из списка" />
            </Box>
            <Typography variant="body2" color="text.secondary" sx={{ whiteSpace: 'pre-wrap' }}>
              {(p.complaint || '').slice(0, 200)}
            </Typography>
            <Typography variant="caption" sx={{ display: 'block', fontFamily: 'monospace' }}>
              {p.diff_stat}
            </Typography>
            <Box sx={{ display: 'flex', gap: 1, mt: 0.75 }}>
              <Button size="small" onClick={() => showSelffixDiff(p.id)}>
                {sfDiff[p.id] ? 'Скрыть diff' : 'Показать diff'}
              </Button>
              <Button size="small" variant="contained" onClick={() => decideSelffix(p.id, 'approve')}>
                Одобрить
              </Button>
              <Button size="small" onClick={() => decideSelffix(p.id, 'reject')}>Отклонить</Button>
            </Box>
            {sfDiff[p.id] && (
              <Box component="pre" sx={{
                mt: 0.75, p: 1, bgcolor: 'grey.900', color: 'grey.100', fontSize: 11,
                maxHeight: 260, overflow: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>
                {sfDiff[p.id]}
              </Box>
            )}
          </Box>
        ))}
        {visProposals.map(p => (
          <Box key={p.id} sx={{ px: 2, py: 1, borderBottom: '1px solid', borderColor: 'divider' }}>
            <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5 }}>
              <Typography variant="subtitle2" sx={{ flex: 1 }}>
                <Chip label={p.risk} size="small" sx={{ mr: 1, height: 20, fontSize: 11 }}
                  color={p.risk === 'R2' ? 'error' : 'warning'} />
                {p.title}
              </Typography>
              <DismissButton entry={p} title="Скрыть предложение" />
            </Box>
            <Typography variant="body2" color="text.secondary" sx={{ whiteSpace: 'pre-wrap' }}>
              {p.problem}
            </Typography>
            <Typography variant="caption" sx={{
              display: 'block', bgcolor: 'grey.200', p: 0.75, mt: 0.5,
              whiteSpace: 'pre-wrap', fontFamily: 'monospace', fontSize: 11.5 }}>
              {p.patch_text}
            </Typography>
            <Box sx={{ display: 'flex', gap: 1, mt: 0.75 }}>
              <Button size="small" variant="contained" onClick={() => decide(p.id, 'approve')}>
                Одобрить
              </Button>
              <Button size="small" onClick={() => decide(p.id, 'reject')}>Отклонить</Button>
            </Box>
          </Box>
        ))}
        {groups.map(([tid, qs]) => (
          <MenuItem key={tid} onClick={() => openAnswer(tid, qs)}
            sx={{ whiteSpace: 'normal', py: 1, display: 'block' }}>
            <Typography variant="subtitle2" sx={{ fontFamily: 'monospace', fontSize: 12 }}>
              {tid}
            </Typography>
            {qs.filter(q => !isDismissed(prefs, notificationId(q))).map(q => (
              <Box key={q.id} sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.5 }}>
                <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                  <b>{q.field}</b>: {q.question}
                </Typography>
                <Tooltip title="Скрыть вопрос">
                  <IconButton size="small" aria-label="Скрыть вопрос"
                    onClick={e => { e.stopPropagation(); dismiss(q); }} sx={{ flex: 'none' }}>
                    <DismissIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
              </Box>
            ))}
          </MenuItem>
        ))}
      </Menu>
      <Dialog open={!!answering} onClose={() => setAnswering(null)} maxWidth="sm" fullWidth>
        <DialogTitle>
          <Typography variant="h6" component="span">Answer: </Typography>
          <Typography variant="subtitle2" component="span" sx={{ fontFamily: 'monospace' }}>
            {answering?.task_id}
          </Typography>
        </DialogTitle>
        <DialogContent dividers>
          {answering?.questions.map(q => (
            <Box key={q.id} sx={{ mb: 2 }}>
              <Typography variant="subtitle2">{q.field}</Typography>
              <Typography variant="body2">{q.question}</Typography>
              {!!q.image && (
                <Box component="img" src={q.image} alt={q.field}
                     sx={{ display: 'block', maxWidth: '100%', border: 1,
                           borderColor: 'divider', borderRadius: 1, my: 1 }} />
              )}
              {!!q.why && (
                <Typography variant="caption" color="text.secondary" display="block">
                  {q.why}
                </Typography>
              )}
              <TextField fullWidth size="small" sx={{ mt: 1 }}
                value={draft[q.field] || ''}
                onChange={e => setDraft(d => ({ ...d, [q.field]: e.target.value }))} />
              <Box sx={{ display: 'flex', gap: 2 }}>
                <FormControlLabel control={
                  <Checkbox size="small" checked={!!flags[q.field]?.env}
                    onChange={e => setFlags(f => ({ ...f, [q.field]: { ...f[q.field], env: e.target.checked } }))} />
                } label={<Typography variant="caption">в env контейнера (deploy)</Typography>} />
                <FormControlLabel control={
                  <Checkbox size="small" checked={!!flags[q.field]?.secret}
                    onChange={e => setFlags(f => ({ ...f, [q.field]: { ...f[q.field], secret: e.target.checked } }))} />
                } label={<Typography variant="caption">секрет (не светить в коде)</Typography>} />
              </Box>
            </Box>
          ))}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setAnswering(null)}>Cancel</Button>
          <Button variant="contained" disabled={busy ||
            !Object.values(draft).some(v => v.trim())} onClick={submit}>
            Send answers
          </Button>
        </DialogActions>
      </Dialog>
      <Dialog open={fixDialog} onClose={() => setFixDialog(false)} maxWidth="sm" fullWidth>
        <DialogTitle>Заявить проблему платформе</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            Команда сделает снимок выбранной области, починит копию, прогонит
            гейты — diff придёт сюда на ревью. В живой репозиторий попадёт
            только после «Одобрить».
          </Typography>
          <FormControl fullWidth size="small" sx={{ mb: 1 }}>
            <InputLabel>Область</InputLabel>
            <Select value={fixArea} label="Область"
              onChange={e => setFixArea(e.target.value)}>
              <MenuItem value="web-ui-frontend">интерфейс (web-ui-frontend)</MenuItem>
              <MenuItem value="platform">платформа конвейера (строгий гейт: обязателен зелёный pytest-тест + рестарт затронутых сервисов)</MenuItem>
            </Select>
          </FormControl>
          <TextField
            fullWidth multiline minRows={4} size="small"
            placeholder="Опишите, что не так: вкладка, что видно, что должно быть…"
            value={fixText} onChange={e => setFixText(e.target.value)} />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setFixDialog(false)}>Cancel</Button>
          <Button variant="contained" disabled={fixBusy || fixText.trim().length < 10}
            onClick={fileSelfFix}>
            Запустить self-fix
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
};

// compact LLM-server status chip (backend proxies /health+/cache with a
// server-side TTL cache; the frontend polls the backend, never the GPU)
function LlmStatusWidget() {
  const [d, setD] = useState(null);
  const [anchor, setAnchor] = useState(null);
  const [err, setErr] = useState(false);
  const load = () => fetch('/api/llm-status').then(r => r.json())
    .then(x => { setD(x); setErr(false); }).catch(() => setErr(true));
  useEffect(() => { load(); const t = setInterval(load, 60000); return () => clearInterval(t); }, []);
  const h = (d && d.health) || {};
  let color = 'success.main';
  if (!d || d.configured === false || err || d.stale) color = 'error.main';
  else if (h.busy || (h.queued || 0) > 0) color = 'warning.main';
  const label = d && d.configured !== false
    ? `GPU ${h.in_flight ?? '?'}/${h.slots ?? '?'} · q${h.queued ?? 0}` : 'GPU —';
  return (
    <>
      <Tooltip title="Состояние LLM-сервера">
        <Box component="button" onClick={(e) => { setAnchor(e.currentTarget); load(); }}
          sx={{ background: 'none', border: 'none', color: 'inherit', cursor: 'pointer',
                display: 'flex', alignItems: 'center', gap: 0.5, px: 1, fontSize: 13 }}>
          <Box sx={{ width: 9, height: 9, borderRadius: '50%', bgcolor: color }} />
          <span>{label}</span>
        </Box>
      </Tooltip>
      <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}>
        <MenuItem onClick={() => setAnchor(null)}
          sx={{ display: 'block', maxWidth: 360, whiteSpace: 'pre-wrap', fontSize: 12 }}>
          {d && d.configured !== false
            ? `in_flight ${h.in_flight} · queued ${h.queued} · busy_for_s ${h.busy_for_s}\n` +
              `probe: ${h.capability_probe} · model: ${h.model}\n` +
              `slots ${h.slots} @ ${h.slot_ctx} · cap ${h.max_tokens_cap}\n` +
              `cache hit ${(d.cache || {}).hit_rate} · stale ${(d.cache || {}).stale_s}\n` +
              `данные: ${d.age_s}с${d.stale ? ' (STALE)' : ''}`
            : 'LLM-сервер не настроен (LLM_PROVIDER_URL)'}
        </MenuItem>
      </Menu>
    </>
  );
}

const Navigation = ({ children }) => {
  const location = useLocation();

  const isActive = (path) => location.pathname === path;

  return (
    <>
      <AppBar position="static">
        <Container maxWidth="xl">
          <Toolbar disableGutters>
            <Typography
              variant="h6"
              noWrap
              component="div"
              sx={{ mr: 2, display: { xs: 'none', md: 'flex' } }}
            >
              MCP Agent Dashboard
            </Typography>

            <Box sx={{ flexGrow: 1, display: { xs: 'flex', md: 'none' } }}>
              <Typography
                variant="h6"
                noWrap
                component="div"
                sx={{ flexGrow: 1 }}
              >
                MCP
              </Typography>
            </Box>

            <Box sx={{ flexGrow: 1 }} />

            <ClarificationBell />

            <Box sx={{ display: 'flex', gap: 1 }}>
              <Button
                component={Link}
                to="/"
                variant={isActive('/') ? 'outlined' : 'text'}
                color="inherit"
              >
                Dashboard
              </Button>
              <Button
                component={Link}
                to="/team"
                variant={isActive('/team') ? 'outlined' : 'text'}
                color="inherit"
              >
                Team
              </Button>
              <Button
                component={Link}
                to="/tasks"
                variant={isActive('/tasks') ? 'outlined' : 'text'}
                color="inherit"
              >
                Tasks
              </Button>
              <Button
                component={Link}
                to="/deployments"
                variant={isActive('/deployments') ? 'outlined' : 'text'}
                color="inherit"
              >
                Deployments
              </Button>
              <Button
                component={Link}
                to="/products"
                variant={isActive('/products') ? 'outlined' : 'text'}
                color="inherit"
              >
                Products
              </Button>
              <Button
                component={Link}
                to="/it-lead"
                variant={isActive('/it-lead') ? 'outlined' : 'text'}
                color="inherit"
              >
                IT Lead
              </Button>
            </Box>
          </Toolbar>
        </Container>
      </AppBar>
      <Container maxWidth="xl" sx={{ mt: 4, mb: 4 }}>
        {children}
      </Container>
    </>
  );
};

export default Navigation;