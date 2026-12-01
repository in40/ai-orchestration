import React, { useState, useEffect } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  Card,
  CardContent,
  Typography,
  Box,
  Button,
  CircularProgress,
  Alert,
  Checkbox,
  FormControlLabel,
  Grid,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Paper,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  TextField,
  FormControl,
  InputLabel,
  Select,
  MenuItem,
  IconButton,
  Drawer,
  Link,
  Tooltip
} from '@mui/material';
import { Add as AddIcon, Edit as EditIcon, History as HistoryIcon, Delete as DeleteIcon, OpenInNew as OpenInNewIcon, Close as CloseIcon, Description as DescriptionIcon, Launch as LaunchIcon, Refresh as RefreshIcon, Build as BuildIcon, RestartAlt as RestartAltIcon, Visibility as VisibilityIcon, ContentCopy as CopyIcon, Archive as ArchiveIcon, Unarchive as UnarchiveIcon, StopCircle as StopIcon } from '@mui/icons-material';
import axios from 'axios';

// Import enhanced AddTaskForm component
import AddTaskForm from './enhanced/AddTaskForm';
import PageHeader from './PageHeader';
import ArtifactBlock from './ArtifactBlock';

// Native attachments shipped with the task (photos): thumbnails + download.
const TaskAttachments = ({ taskId }) => {
  const [files, setFiles] = useState([]);
  useEffect(() => {
    let alive = true;
    axios.get(`/api/tasks/${taskId}/attachments`)
      .then(r => { if (alive) setFiles(r.data.files || []); })
      .catch(() => {});
    return () => { alive = false; };
  }, [taskId]);
  if (!files.length) return null;
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="subtitle2" gutterBottom>
        Файлы запросившего ({files.length})
      </Typography>
      <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
        {files.map(f => (
          <Link key={f.name} href={`/api/tasks/${taskId}/attachments/${encodeURIComponent(f.name)}`}
                underline="none" title={`${f.name} (${Math.round(f.size / 1024)} КБ)`}>
            <Box sx={{ textAlign: 'center' }}>
              <Box component="img" src={`/api/tasks/${taskId}/attachments/${encodeURIComponent(f.name)}`}
                   alt={f.name}
                   sx={{ width: 96, height: 96, objectFit: 'cover', borderRadius: 1,
                        border: 1, borderColor: 'divider', display: 'block' }} />
              <Typography variant="caption" color="text.secondary" noWrap
                          sx={{ maxWidth: 96, display: 'block' }}>
                {f.name.replace(/^\d+-/, '')}
              </Typography>
            </Box>
          </Link>
        ))}
      </Box>
    </Box>
  );
};

class TableBoundary extends React.Component {
  // One bad row must not blank the whole dashboard: without this, a render error
  // anywhere in the table unmounts the app and the user sees a white page with
  // no clue what broke.
  constructor(props) {
    super(props);
    this.state = { err: null };
  }
  static getDerivedStateFromError(e) {
    return { err: String((e && e.message) || e) };
  }
  componentDidCatch(e) {
    console.error('tasks table failed to render', e);
  }
  render() {
    if (this.state.err) {
      return (
        <Box sx={{ p: 2 }}>
          <Typography color="error.main">Таблица задач не отрисовалась: {this.state.err}</Typography>
          <Typography variant="caption" color="text.secondary">
            Обнови страницу (Ctrl+F5). Если повторяется — этот текст ищет
            разработчик в консоли браузера и в логе frontend-сервиса.
          </Typography>
        </Box>
      );
    }
    return this.props.children;
  }
}

class RowBoundary extends React.Component {
  // If one row cannot render, the board must still tell us WHICH one.
  constructor(props) {
    super(props);
    this.state = { err: null };
  }
  static getDerivedStateFromError(e) {
    return { err: String((e && e.message) || e) };
  }
  render() {
    if (this.state.err) {
      return (
        <TableRow>
          <TableCell colSpan={7} sx={{ color: 'error.main' }}>
            строка {String(this.props.task && (this.props.task.id || this.props.task.task_id))}: {this.state.err}
          </TableCell>
        </TableRow>
      );
    }
    return this.props.children;
  }
}

const TaskManagement = () => {
  const [tasks, setTasks] = useState([]);
  const [showArchived, setShowArchived] = useState(false);
  const [delTask, setDelTask] = useState(null);
  const [delWord, setDelWord] = useState('');
  const [agents, setAgents] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [openTaskDialog, setOpenTaskDialog] = useState(false);
  const [openHistoryDialog, setOpenHistoryDialog] = useState(false);
  const [selectedTaskHistory, setSelectedTaskHistory] = useState(null);
  const [openFilePreview, setOpenFilePreview] = useState(false);
  const [previewFileContent, setPreviewFileContent] = useState('');
  const [previewFileName, setPreviewFileName] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  // Enhanced task form state with all required fields for MCP integration
  const [enhancedTaskData, setEnhancedTaskData] = useState({
    title: '',
    description: '',
    assignee: 'IT Lead',  // Default to IT Lead for intelligent routing
    priority: 'medium',
    dueDate: '',
    tags: [],
    context: {},
    dependencies: []
  });
  // Rework dialog state
  const [openReworkDialog, setOpenReworkDialog] = useState(false);
  const [detailTask, setDetailTask] = useState(null);
  const [codeView, setCodeView] = useState(null);

  const openCodeBrowser = async (task) => {
    // git_url looks like ssh://…/mcp-results/tree/main/results/<task>:
    // the leading slash matters, otherwise "mcp-results/tree" matches first.
    const m = (task.git_url || '').match(/\/results\/([^/?#]+)/);
    const candidates = [...new Set([m ? m[1] : null, task.id].filter(Boolean))];
    const dir = candidates[0];
    setCodeView({ dir, files: [], loading: true, sel: null, content: '' });
    for (const cand of candidates) {
      try {
        const r = await axios.get(`/api/git/browse/${encodeURIComponent(cand)}`);
        const files = r.data.files || [];
        setCodeView({ dir: cand, files, loading: false, sel: files[0] || null, content: '' });
        if (files[0]) loadFileContent(files[0]);
        return;
      } catch (e) { /* try next candidate */ }
    }
    setCodeView({ dir, files: [], loading: false, sel: null, content: '',
                  error: 'Artifact tree not found in results repo' });
  };

  const isImageFile = (name) => /\.(png|jpe?g|gif|webp|ico|bmp|svg)$/i.test(name || '');

  const loadFileContent = async (f) => {
    setCodeView(cv => ({ ...cv, sel: f, content: 'loading…' }));
    if (isImageFile(f.name)) {   // rendered via <img src>, no text fetch
      setCodeView(cv => ({ ...cv, content: '' }));
      return;
    }
    try {
      const r = await axios.get(f.url, { responseType: 'text', transformResponse: [d => d] });
      const text = typeof r.data === 'string' ? r.data : JSON.stringify(r.data, null, 2);
      setCodeView(cv => ({ ...cv, content: text.length > 200000
        ? text.slice(0, 200000) + '\n… (truncated, use raw link)' : text }));
    } catch (e) {
      setCodeView(cv => ({ ...cv, content: '(failed to load file)' }));
    }
  };

  // clipboard with fallback: the UI is served over plain http on the LAN,
  // where navigator.clipboard is unavailable (non-secure context)
  const copyText = async (text, label) => {
    if (!text) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return;
      }
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    } catch (e) {
      window.prompt('Copy ' + (label || 'text'), text);
    }
  };
  const [selectedTaskForRework, setSelectedTaskForRework] = useState(null);
  const [reworkForm, setReworkForm] = useState({
    issue_description: '',
    additional_comments: '',
    priority: 'medium'
  });

  useEffect(() => {
    const fetchData = async () => {
      try {
        setLoading(true);
        const [tasksResponse, agentsResponse] = await Promise.all([
          axios.get('/api/tasks'),
          axios.get('/api/agents')
        ]);
        
        setTasks(tasksResponse.data);
        setAgents(agentsResponse.data);
        setError(null);
      } catch (err) {
        setError('Failed to load tasks or agents');
        console.error('Error loading tasks or agents:', err);
      } finally {
        setLoading(false);
      }
    };

    fetchData();
  }, []);

  // Open the enhanced task dialog with default values
  const handleAddTask = () => {
    setEnhancedTaskData({
      title: '',
      description: '',
      assignee: 'IT Lead',
      priority: 'medium',
      dueDate: '',
      tags: [],
      context: {},
      dependencies: []
    });
    setOpenTaskDialog(true);
  };

  const handleCloseTaskDialog = () => {
    setOpenTaskDialog(false);
  };

  // Submit enhanced task with full metadata
  const handleEnhancedTaskSubmit = async (taskData) => {
    try {
      const tid = taskData.task_id || taskData.id || `task-${Date.now()}`;
      const assignRes = await axios.post('/api/tasks/assign', {
        ...taskData,
        id: tid
      });
      // the backend echoes the id it actually created - trust it for uploads
      const realTid = assignRes.data?.task_id || tid;

      // native attachments: upload right after the task exists
      const files = (taskData.attachments || []).filter(f => f instanceof File);
      for (const f of files) {
        try {
          const fd = new FormData();
          fd.append('file', f);
          await axios.post(`/api/tasks/${realTid}/attachments`, fd,
            { headers: { 'Content-Type': 'multipart/form-data' } });
        } catch (e) {
          alert(`Файл ${f.name} не загружен: ${e.response?.data?.detail || e.message}`);
        }
      }

      // Refresh tasks from server to show assigned status and routing results
      const response = await axios.get('/api/tasks');
      setTasks(response.data);

      handleCloseTaskDialog();
    } catch (err) {
      console.error('Error assigning task:', err);
      alert(`Failed to assign task: ${err.response?.data?.error || 'Unknown error'}`);
    }
  };

  // Update enhanced form field
  const handleEnhancedInputChange = (field) => (e) => {
    setEnhancedTaskData(prev => ({
      ...prev,
      [field]: e.target.value
    }));
  };

  // Legacy: keep for any existing references, redirects to enhanced version
  const handleInputChange = handleEnhancedInputChange;

  const handleViewHistory = async (taskId) => {
    try {
      const response = await axios.get(`/api/tasks/${taskId}/history`);
      setSelectedTaskHistory(response.data);
      setOpenHistoryDialog(true);
    } catch (err) {
      console.error('Error loading task history:', err);
      alert('Failed to load task history');
    }
  };

  const handleCloseHistoryDialog = () => {
    setOpenHistoryDialog(false);
    setSelectedTaskHistory(null);
  };

  const [permNow, setPermNow] = useState(Date.now() / 1000);
  useEffect(() => {
    const pending = selectedTaskHistory?.pending_permission;
    if (!pending?.asked_at) return;
    const t = setInterval(() => setPermNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, [selectedTaskHistory?.pending_permission?.asked_at]);

  const resolvePermission = async (decision) => {
    const tid = selectedTaskHistory?.task_id;
    try {
      await axios.post(`/api/tasks/${tid}/permission`, { decision });
      const r = await axios.get(`/api/tasks/${tid}/history`);
      setSelectedTaskHistory(r.data);
    } catch (err) {
      alert(`Failed to ${decision} permission: ${err?.response?.detail || err.message}`);
    }
  };

  const handleOpenFilePreview = async (task) => {
    try {
      setPreviewLoading(true);
      const taskId = task.task_id || task.id;
      const filename = 'result.md'; // Default to result.md for Markdown files
      
      const response = await axios.get(`/api/tasks/${taskId}/files/${filename}`);
      setPreviewFileContent(response.data.content);
      setPreviewFileName(response.data.filename || filename);
      setOpenFilePreview(true);
    } catch (err) {
      console.error('Error loading file preview:', err);
      alert('Failed to load file preview');
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleCloseFilePreview = () => {
    setOpenFilePreview(false);
    setPreviewFileContent('');
    setPreviewFileName('');
  };

  const handleDelete = async (taskId) => {
    if (!window.confirm("Are you sure?")) return;    try {
      await axios.post('/api/tasks/delete', { task_id: taskId });
      // Refresh tasks from server
      const response = await axios.get('/api/tasks');
      setTasks(response.data);
    } catch (err) {
      console.error("Error deleting task:", err);
      alert("Failed to delete task");
    }
  };

  // /api/tasks maps task_id -> id and drops the `archived` column, so
  // task.task_id was undefined: every "В архив..." click POSTed to
  // /api/tasks/undefined/archive, matched no row (success:false, HTTP 200)
  // and the UI never changed -> "кнопки не работают".
  const tidOf = (t) => (t ? (t.task_id || t.id) : '');

  // The list endpoint does not expose `archived`, so remember toggles per
  // browser (localStorage). If the backend starts returning the flag, it wins.
  const ARCHIVE_LS_KEY = 'archivedTaskIds';
  const loadArchivedIds = () => {
    try { return new Set(JSON.parse(localStorage.getItem(ARCHIVE_LS_KEY) || '[]')); }
    catch (e) { return new Set(); }
  };
  const [archivedIds, setArchivedIds] = useState(loadArchivedIds);
  const markArchived = (tid, archived) => {
    const next = new Set(archivedIds);
    if (archived) next.add(tid); else next.delete(tid);
    setArchivedIds(next);
    try { localStorage.setItem(ARCHIVE_LS_KEY, JSON.stringify([...next])); } catch (e) { /* private mode */ }
  };
  const isArchived = (t) => (typeof t.archived === 'boolean' ? t.archived : archivedIds.has(tidOf(t)));

  // ---- triage: the board had 70+ rows and no way to see what needs a human ----
  const ATTENTION = ['awaiting_input', 'needs_revision', 'blocked', 'failed'];
  const ACTIVE = ['in_progress', 'rework_in_progress', 'review', 'submitted', 'pending', 'queued'];
  const needsAttention = (t) => ATTENTION.includes(t.status);
  const isActive = (t) => ACTIVE.includes(t.status);
  // A blocked task is not an alarm: it waits on another task and wakes up by
  // itself. Counting it into "требуют внимания" made a healthy chain look like
  // four broken tasks.
  const isAlarm = (t) => (t.status === 'blocked' ? false : needsAttention(t));
  const [view, setView] = useState('attention');   // attention | active | all
  const VIEW_LABELS = { attention: 'Требуют внимания', active: 'В работе', all: 'Все' };
  const rank = (t) => (isAlarm(t) ? 0 : isActive(t) ? 1 : t.status === 'blocked' ? 2 : 3);
  const inView = (t) => view === 'all'
    ? true
    : view === 'active'
      ? (isActive(t) || t.status === 'blocked')
      : isAlarm(t);
  const visibleTasks = tasks.filter(t => showArchived || !isArchived(t));
  const counts = {
    // counted over what the board can actually show: counting archived rows here
    // produced "Требуют внимания (1)" above an empty table
    attention: visibleTasks.filter(isAlarm).length,
    active: visibleTasks.filter(t => isActive(t) || t.status === 'blocked').length,
    all: visibleTasks.length,
  };
  const hiddenByArchive = tasks.length - visibleTasks.length;

  const doArchive = async (task) => {
    const tid = tidOf(task);
    const next = !isArchived(task);
    try {
      const r = await axios.post(`/api/tasks/${encodeURIComponent(tid)}/archive`, { archived: next });
      if (r.data && r.data.success === false) {
        alert('Не удалось: задача не найдена (' + tid + ')');
        return;
      }
      markArchived(tid, next);
      const response = await axios.get('/api/tasks');
      setTasks(response.data);
    } catch (err) {
      alert('Не удалось: ' + (err.response?.data?.detail || err.message));
    }
  };

  const doDelete = async () => {
    try {
      const r = await axios.post(`/api/tasks/${encodeURIComponent(tidOf(delTask))}/delete`,
        { confirm: delWord });
      if (r.data && r.data.success === false) {
        alert('Не удалено: ' + r.data.error);
        return;
      }
      setDelTask(null); setDelWord('');
      const response = await axios.get('/api/tasks');
      setTasks(response.data);
    } catch (err) {
      alert('Не удалось: ' + (err.response?.data?.detail || err.message));
    }
  };

  const handleRefreshTasks = async () => {
    try {
      setLoading(true);
      await axios.post('/api/tasks/refresh-status');
      const response = await axios.get('/api/tasks');
      setTasks(response.data);
    } catch (err) {
      console.error("Error refreshing tasks:", err);
      alert("Failed to refresh tasks");
    } finally {
      setLoading(false);
    }
  };

  const handleRedeploy = async (task) => {
    const taskId = task.task_id || task.id;
    if (!window.confirm(`Redeploy task ${taskId}? This will create a new deployment from the existing git code.`)) return;

    try {
      const response = await axios.post(`/api/tasks/${taskId}/redeploy`);
      alert(response.data.message || "Task redeployed successfully!");
      // Refresh tasks to show updated deployment
      const tasksResponse = await axios.get('/api/tasks');
      setTasks(tasksResponse.data);
    } catch (err) {
      console.error("Error redeploying task:", err);
      alert(`Failed to redeploy: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const handleCancel = async (task) => {
    const taskId = task.task_id || task.id;
    if (!window.confirm(
        `Stop task ${taskId}?\n` +
        'The running coder build session will be aborted and the task marked ' +
        'cancelled. You can restart it later from the failed step.')) return;
    try {
      const response = await axios.post(`/api/tasks/${taskId}/cancel`);
      const res = response.data?.result || {};
      alert(res.session_aborted
        ? 'Задача остановлена, сборка прервана.'
        : 'Задача помечена остановленной (живой сборочной сессии не найдено).');
      const tasksResponse = await axios.get('/api/tasks');
      setTasks(tasksResponse.data);
    } catch (err) {
      console.error("Error cancelling task:", err);
      alert(`Failed to stop: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const handleRestart = async (task) => {
    const taskId = task.task_id || task.id;
    if (!window.confirm(
        `Restart task ${taskId} from the failed step?\n` +
        'The pipeline picks the step automatically: coder session resume / ' +
        'rebuild from artifact, gates rerun, or redeploy - whatever did not ' +
        'complete. Nothing is rebuilt twice.')) return;
    try {
      const response = await axios.post(`/api/tasks/${taskId}/restart`, { from_step: 'auto' });
      const res = response.data?.result || {};
      alert(`Restarting from "${res.restarted_from || 'auto'}"` +
            (res.workspace ? ' (coder workspace resumed)' : ''));
      const tasksResponse = await axios.get('/api/tasks');
      setTasks(tasksResponse.data);
    } catch (err) {
      console.error("Error restarting task:", err);
      alert(`Failed to restart: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const handleOpenReworkDialog = (task) => {
    setSelectedTaskForRework(task);
    setReworkForm({
      issue_description: '',
      additional_comments: '',
      priority: 'medium'
    });
    setOpenReworkDialog(true);
  };

  const handleCloseReworkDialog = () => {
    setOpenReworkDialog(false);
    setSelectedTaskForRework(null);
    setReworkForm({
      issue_description: '',
      additional_comments: '',
      priority: 'medium'
    });
  };

  const handleReworkSubmit = async () => {
    if (!selectedTaskForRework) return;

    try {
      const taskId = selectedTaskForRework.id;
      await axios.post(`/api/tasks/${taskId}/request-rework`, {
        task_id: taskId,
        ...reworkForm
      });

      alert("Rework request submitted successfully!");
      handleCloseReworkDialog();

      // Refresh tasks from server
      const response = await axios.get('/api/tasks');
      setTasks(response.data);
    } catch (err) {
      console.error("Error submitting rework request:", err);
      const errorMsg = err.response?.data?.detail || err.response?.data?.message || err.message || 'Unknown error';
      alert(`Failed to request rework: ${errorMsg}`);
    }
  };

  const handleReworkInputChange = (field) => (e) => {
    setReworkForm(prev => ({
      ...prev,
      [field]: e.target.value
    }));
  };

  if (loading) {
    return (
      <Box display="flex" justifyContent="center" alignItems="center" height="50vh">
        <CircularProgress />
      </Box>
    );
  }

  if (error) {
    return (
      <Alert severity="error">{error}</Alert>
    );
  }

  return (
    <Grid container spacing={3}>
      <Grid item xs={12}>
        <PageHeader title="Task Management">
          <FormControlLabel
            control={<Checkbox size="small" checked={showArchived}
              onChange={e => setShowArchived(e.target.checked)} />}
            label={<Typography variant="body2">архив</Typography>}
          />
          <Button
            variant="outlined"
            startIcon={<RefreshIcon />}
            onClick={handleRefreshTasks}
          >
            Refresh
          </Button>
          <Button
            variant="contained"
            startIcon={<AddIcon />}
            onClick={handleAddTask}
          >
            Add Task
          </Button>
        </PageHeader>
      </Grid>

      <Grid item xs={12}>
        <Card>
          <CardContent>
            {/* One click to "what do I have to look at": attention first, active
                next, everything only on demand */}
            <Box sx={{ display: 'flex', gap: 1, mb: 1.5, flexWrap: 'wrap' }}>
              {['attention', 'active', 'all'].map((v) => (
                <Chip
                  key={v}
                  size="small"
                  label={`${VIEW_LABELS[v]} (${counts[v]})`}
                  color={view === v ? 'primary' : 'default'}
                  variant={view === v ? 'filled' : 'outlined'}
                  onClick={() => setView(v)}
                />
              ))}
            </Box>
            <TableBoundary>
            <TableContainer component={Paper}>
              <Table sx={{ minWidth: 650 }} aria-label="tasks table">
                <TableHead>
                  <TableRow>
                    <TableCell>Title</TableCell>
                    <TableCell>Description</TableCell>
                    <TableCell>Assignee</TableCell>
                    <TableCell>Status</TableCell>
                    <TableCell>Priority</TableCell>
                    <TableCell>Progress</TableCell>
                    <TableCell align="right">Actions</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {/* an empty table with a highlighted chip looks like a bug:
                      say why it is empty */}
                  {visibleTasks.filter(inView).length === 0 && (
                    <TableRow>
                      <TableCell colSpan={7} sx={{ color: 'text.secondary', py: 3 }}>
                        {VIEW_LABELS[view]} — пусто.
                        {hiddenByArchive > 0
                          ? ` В архиве скрыто задач: ${hiddenByArchive} (сними галочку «архив»).`
                          : ' Смени фильтр сверху.'}
                      </TableCell>
                    </TableRow>
                  )}
                  {visibleTasks.filter(inView)
                    .sort((a, b) => rank(a) - rank(b)
                      || String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
                    .map((task) => (
                    <RowBoundary key={task.id} task={task}>
                    <TableRow
                      sx={{ '&:last-child td, &:last-child th': { border: 0 } }}
                    >
                      <TableCell component="th" scope="row" sx={{ maxWidth: 260 }}>
                        <Tooltip title={task.title} placement="top">
                          <Typography variant="body2" noWrap>{task.title}</Typography>
                        </Tooltip>
                        {/* the reason is the triage signal: "what stopped it" */}
                        {task.status_reason && (
                          <Tooltip title={task.status_reason} placement="bottom-start">
                            <Typography
                              variant="caption"
                              sx={{
                                display: 'block', maxWidth: 260,
                                color: task.status === 'blocked'
                                  ? 'text.secondary' : 'error.main',
                              }}
                              noWrap
                            >
                              {task.status === 'blocked' ? '⏳ ' : '⚠ '}
                              {task.status_reason}
                            </Typography>
                          </Tooltip>
                        )}
                      </TableCell>
                      <TableCell sx={{ maxWidth: 300 }}>
                        <Tooltip title="Click to view and copy the full description" placement="top">
                          <Typography
                            variant="body2" color="text.secondary" noWrap
                            onClick={() => setDetailTask(task)}
                            sx={{ cursor: 'pointer', textDecoration: 'underline dotted' }}
                          >
                            {task.description || '-'}
                          </Typography>
                        </Tooltip>
                      </TableCell>
                      <TableCell>{task.assignee}</TableCell>
                      <TableCell>
                        <Chip 
                          label={task.status} 
                          size="small" 
                          color={
                            task.status === 'completed' || task.status === 'done' ? 'success' : 
                            task.status === 'in-progress' || task.status === 'in_progress' ? 'info' : 
                            task.status === 'awaiting_input' ? 'warning' : 
                            task.status === 'queued' ? 'warning' :
                            task.status === 'pending' ? 'warning' : 'default'
                          } 
                        />
                      </TableCell>
                      <TableCell>
                        <Chip 
                          label={task.priority} 
                          size="small" 
                          color={
                            task.priority === 'critical' ? 'error' : 
                            task.priority === 'high' ? 'warning' : 
                            task.priority === 'medium' ? 'info' : 'default'
                          } 
                        />
                      </TableCell>
                      <TableCell>
                        <Box sx={{ display: 'flex', alignItems: 'center' }}>
                          <Box sx={{ width: '100%', mr: 1 }}>
                            <div style={{ height: 8, backgroundColor: '#e0e0e0', borderRadius: 4 }}>
                              <div 
                                style={{ 
                                  height: '100%', 
                                  width: `${task.progress}%`, 
                                  backgroundColor: task.priority === 'high' ? '#f44336' : task.priority === 'medium' ? '#ff9800' : '#4caf50',
                                  borderRadius: 4
                                }} 
                              />
                            </div>
                          </Box>
                          <Typography variant="body2">{task.progress}%</Typography>
                        </Box>
                      </TableCell>
                      <TableCell align="right">
                      {/* View Result Button - shows for completed tasks with git_url */}
                      {task.git_url && (task.status === 'done' || task.status === 'completed') && (
                        <IconButton
                          color="success"
                          aria-label="view result"
                          onClick={() => openCodeBrowser(task)}
                          title="View Generated Code"
                        >
                          <DescriptionIcon />
                        </IconButton>
                      )}
                      {/* View Deployed App Button - shows for tasks with deployment_url */}
                      {task.deployment_url && (
                        <IconButton
                          color="secondary"
                          aria-label="view deployed app"
                          onClick={() => window.open(task.deployment_url, '_blank')}
                          title="View Deployed App"
                        >
                          <LaunchIcon />
                        </IconButton>
                      )}
                      {/* Redeploy Button - shows for tasks with git_url but no deployment */}
                      {task.git_url && !task.deployment_url && (task.status === 'done' || task.status === 'completed') && (
                        <IconButton
                          color="primary"
                          aria-label="redeploy"
                          onClick={() => handleRedeploy(task)}
                          title="Redeploy Task"
                        >
                          <BuildIcon />
                        </IconButton>
                      )}
                      {/* Stop button: abort an active build/gate run (cancelled
                          is terminal; the task can be restarted later) */}
                      {['submitted', 'in_progress', 'review', 'awaiting_input',
                        'rework_in_progress'].includes(task.status) && (
                        <IconButton
                          color="error"
                          aria-label="stop task"
                          onClick={() => handleCancel(task)}
                          title="Stop task (cancel run)"
                        >
                          <StopIcon />
                        </IconButton>
                      )}
                      {/* Restart-from-failed-step: cheap retry that reuses the
                          opencode workspace / built artifact instead of redoing
                          the whole pipeline (backend infers the failed step) */}
                      {['failed', 'needs_revision', 'cancelled'].includes(task.status) && (
                        <IconButton
                          color="success"
                          aria-label="restart from failed step"
                          onClick={() => handleRestart(task)}
                          title="Restart from failed step"
                        >
                          <RefreshIcon />
                        </IconButton>
                      )}
                      {/* Request Rework Button - completed/failed/rejected tasks can all be
                          reworked: needs_revision means a gate rejected the artifact and the
                          requestor's next move IS a rework (backend allows it too) */}
                      {['done', 'completed', 'failed', 'needs_revision'].includes(task.status) && (
                        <IconButton
                          color="warning"
                          aria-label="request rework"
                          onClick={() => handleOpenReworkDialog(task)}
                          title="Request Rework"
                        >
                          <RestartAltIcon />
                        </IconButton>
                      )}
                      <IconButton
                        color="inherit"
                        aria-label="view full task"
                        onClick={() => setDetailTask(task)}
                        title="View / copy full task"
                      >
                        <VisibilityIcon />
                      </IconButton>
                      <IconButton
                        color="primary"
                        aria-label="view history"
                        onClick={() => handleViewHistory(task.id)}
                      >
                        <HistoryIcon />
                      </IconButton>
                      <IconButton
                        color={isArchived(task) ? 'action' : 'default'}
                        aria-label="archive task"
                        onClick={() => doArchive(task)}
                        title={isArchived(task) ? 'Вернуть из архива' : 'В архив (скрыть, без потерь)'}
                      >
                        {isArchived(task) ? <UnarchiveIcon /> : <ArchiveIcon />}
                      </IconButton>
                      <IconButton
                        color="error"
                        aria-label="delete task"
                        onClick={() => { setDelTask(task); setDelWord(''); }}
                        title="Удалить безвозвратно (в trash)"
                      >
                        <DeleteIcon />
                      </IconButton>
                    </TableCell>
                    </TableRow>
                    </RowBoundary>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
            </TableBoundary>
          </CardContent>
        </Card>
      </Grid>

      {/* Task Creation Dialog */}

      {/* Enhanced Add Task Form Dialog */}
      <AddTaskForm
        open={openTaskDialog}
        onClose={handleCloseTaskDialog}
        onSubmit={handleEnhancedTaskSubmit}
        agents={agents}
      />


      {/* Task History Dialog */}
      <Dialog 
        open={openHistoryDialog} 
        onClose={handleCloseHistoryDialog}
        maxWidth="md"
        fullWidth
      >
        <DialogTitle>Task History</DialogTitle>
        <DialogContent>
          {selectedTaskHistory && (
            <Box>
              <Typography variant="h6" gutterBottom>
                {selectedTaskHistory.title}
              </Typography>
              
              <Grid container spacing={2} sx={{ mb: 3 }}>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Task ID</Typography>
                  <Typography variant="body1">{selectedTaskHistory.task_id}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Current Status</Typography>
                  <Chip
                    label={selectedTaskHistory.current_status}
                    size="small"
                    color={
                      selectedTaskHistory.current_status === 'completed' ? 'success' :
                      selectedTaskHistory.current_status === 'in_progress' ? 'info' :
                      selectedTaskHistory.current_status === 'received' ? 'warning' : 'default'
                    }
                  />
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Assigned To</Typography>
                  <Typography variant="body1">{selectedTaskHistory.assigned_to}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Submitter</Typography>
                  <Typography variant="body1">
                    {selectedTaskHistory.submitter} ({selectedTaskHistory.submitter_type})
                  </Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Transport Channel</Typography>
                  <Typography variant="body1">{selectedTaskHistory.transport_channel}</Typography>
                </Grid>
                <Grid item xs={6}>
                  <Typography variant="subtitle2" color="textSecondary">Created At</Typography>
                  <Typography variant="body1">
                    {selectedTaskHistory.created_at ?
                      new Date(selectedTaskHistory.created_at).toLocaleString() :
                      'N/A'}
                  </Typography>
                </Grid>
                {selectedTaskHistory.storage_type && (
                  <Grid item xs={6}>
                    <Typography variant="subtitle2" color="textSecondary">Storage Type</Typography>
                    <Chip
                      label={selectedTaskHistory.storage_type}
                      size="small"
                      color={selectedTaskHistory.storage_type === 'git' ? 'success' : 'default'}
                    />
                  </Grid>
                )}
                {selectedTaskHistory.git_url && (
                  <Grid item xs={12}>
                    <Typography variant="subtitle2" color="textSecondary">Result Location</Typography>
                    
                    {/* Direct Git Server Link (if Git server has HTTP interface) */}
                    <Box sx={{ mt: 1, p: 1, bgcolor: 'primary.light', borderRadius: 1 }}>
                      <Typography variant="caption" color="textSecondary" sx={{ display: 'block', mb: 0.5 }}>
                        Git Server (SSH):
                      </Typography>
                      <Typography variant="body2" sx={{ wordBreak: 'break-all', fontFamily: 'monospace' }}>
                        {selectedTaskHistory.git_url}
                      </Typography>
                    </Box>
                    
                    {/* Web UI HTTP Access */}
                    <Box sx={{ mt: 1, p: 1, bgcolor: 'success.light', borderRadius: 1 }}>
                      <Typography variant="caption" color="textSecondary" sx={{ display: 'block', mb: 0.5 }}>
                        HTTP Access (via Web UI):
                      </Typography>
                      <Link
                        href={`${window.location.origin}/api/git/files/${selectedTaskHistory.task_id}/result.py`}
                        target="_blank"
                        rel="noopener noreferrer"
                        sx={{ wordBreak: 'break-all', display: 'block', mb: 1 }}
                      >
                        {window.location.origin}/api/git/files/{selectedTaskHistory.task_id}/result.py
                      </Link>
                      <Button
                        variant="contained"
                        size="small"
                        startIcon={<OpenInNewIcon />}
                        href={`${window.location.origin}/api/git/files/${selectedTaskHistory.task_id}/result.py`}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Open in New Tab
                      </Button>
                    </Box>
                    
                    {/* Action Buttons */}
                    <Box sx={{ display: 'flex', gap: 1, mt: 1 }}>
                      <Button
                        variant="outlined"
                        size="small"
                        startIcon={<DescriptionIcon />}
                        onClick={() => handleOpenFilePreview(selectedTaskHistory)}
                      >
                        Preview
                      </Button>
                      <Button
                        variant="outlined"
                        size="small"
                        startIcon={<OpenInNewIcon />}
                        href={(selectedTaskHistory.git_url || '').replace('ssh://', 'http://').replace(/:\d+/, '')}
                        target="_blank"
                        rel="noopener noreferrer"
                        disabled={!/^(ssh|https?):\/\//.test(selectedTaskHistory.git_url || '')}
                      >
                        Git Server Web
                      </Button>
                    </Box>
                  </Grid>
                )}
              </Grid>

              <Typography variant="subtitle1" gutterBottom sx={{ mt: 2 }}>
                Status History ({selectedTaskHistory.status_history?.length || 0} changes)
              </Typography>

              {selectedTaskHistory.status_history && selectedTaskHistory.status_history.length > 0 ? (
                <Box>
                  {selectedTaskHistory.status_history.map((entry, index) => (
                    <Paper 
                      key={index} 
                      sx={{ 
                        p: 2, 
                        mb: 1,
                        borderLeft: 4,
                        borderColor: 
                          entry.status === 'completed' ? 'success.main' :
                          entry.status === 'in_progress' ? 'info.main' :
                          entry.status === 'received' ? 'warning.main' : 'grey.500'
                      }}
                    >
                      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                        <Chip 
                          label={entry.status} 
                          size="small"
                          color={
                            entry.status === 'completed' ? 'success' :
                            entry.status === 'in_progress' ? 'info' :
                            entry.status === 'received' ? 'warning' : 'default'
                          }
                        />
                        <Typography variant="caption" color="textSecondary">
                          {entry.datetime ? new Date(entry.datetime).toLocaleString() : `Timestamp: ${entry.timestamp}`}
                        </Typography>
                      </Box>
                      {entry.reason && (
                        <Typography variant="body2" sx={{ mt: 1 }}>
                          {entry.reason}
                        </Typography>
                      )}
                    </Paper>
                  ))}
                </Box>
              ) : (
                <Typography variant="body2" color="textSecondary">
                  No status history available
                </Typography>
              )}

              {selectedTaskHistory.pending_permission && (() => {
                const pp = selectedTaskHistory.pending_permission;
                const left = Math.max(0, Math.round((pp.asked_at || 0) + 180 - permNow));
                return (
                  <Paper sx={{ p: 2, mb: 2, border: 2, borderColor: 'warning.main', bgcolor: 'warning.50' }}>
                    <Typography variant="subtitle2" color="warning.dark" fontWeight="bold">
                      🔒 Agent requests permission — auto-reject in {left}s
                    </Typography>
                    <Typography variant="body2" sx={{ mt: 0.5, fontFamily: 'monospace', wordBreak: 'break-all' }}>
                      {pp.action}: {(pp.resources || []).join(' ; ')}
                    </Typography>
                    <Box sx={{ display: 'flex', gap: 1, mt: 1.5 }}>
                      <Button size="small" variant="contained" color="success" onClick={() => resolvePermission('once')}>
                        Approve once
                      </Button>
                      <Button size="small" variant="outlined" color="success" onClick={() => resolvePermission('always')}>
                        Always allow
                      </Button>
                      <Button size="small" variant="contained" color="error" onClick={() => resolvePermission('reject')}>
                        Deny
                      </Button>
                    </Box>
                  </Paper>
                );
              })()}

              <ArtifactBlock artifact={selectedTaskHistory.artifact} copyText={copyText} />

              {selectedTaskHistory.screenshots?.length > 0 && (
                <Box sx={{ mb: 2 }}>
                  <Typography variant="subtitle1" gutterBottom>Render</Typography>
                  {selectedTaskHistory.screenshots.map((s, i) => (
                    <Link key={i} href={s.url} target="_blank" rel="noopener">
                      <Box component="img" src={s.url} alt={s.stage}
                        sx={{ maxWidth: '100%', border: '1px solid', borderColor: 'grey.400', borderRadius: 1 }} />
                    </Link>
                  ))}
                </Box>
              )}

              <Typography variant="subtitle1" gutterBottom sx={{ mt: 3 }}>
                Team Activity ({selectedTaskHistory.activity?.length || 0} events)
              </Typography>

              {selectedTaskHistory.activity && selectedTaskHistory.activity.length > 0 ? (
                <Box>
                  {selectedTaskHistory.activity.map((ev, index) => (
                    <Paper
                      key={index}
                      sx={{
                        p: 1.5,
                        mb: 1,
                        borderLeft: 4,
                        borderColor:
                          String(ev.event).endsWith('_error') || String(ev.detail).includes('FAIL') ? 'error.main' :
                          ['agent_done', 'qa_gate', 'security_gate', 'deploy_done'].includes(ev.event) ? 'success.main' :
                          ['agent_call', 'deploy', 'file_generated'].includes(ev.event) ? 'info.main' : 'grey.400'
                      }}
                    >
                      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                        <Box>
                          <Chip label={ev.event} size="small" variant="outlined" sx={{ mr: 1 }} />
                          {ev.agent && (
                            <Chip label={ev.agent} size="small" color="primary" variant="outlined" />
                          )}
                        </Box>
                        <Typography variant="caption" color="textSecondary">
                          {ev.ts ? new Date(ev.ts * 1000).toLocaleString() : ''}
                        </Typography>
                      </Box>
                      {ev.detail && (
                        <Typography variant="body2" sx={{ mt: 0.5, wordBreak: 'break-word' }}>
                          {ev.detail}
                        </Typography>
                      )}
                    </Paper>
                  ))}
                </Box>
              ) : (
                <Typography variant="body2" color="textSecondary">
                  No team activity recorded
                </Typography>
              )}
            </Box>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={handleCloseHistoryDialog}>Close</Button>
        </DialogActions>
      </Dialog>

      {/* File Preview Drawer */}
      <Drawer
        anchor="right"
        open={openFilePreview}
        onClose={handleCloseFilePreview}
        PaperProps={{
          sx: { width: '60%', maxWidth: '800px' }
        }}
      >
        <Box sx={{ p: 2, display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderBottom: 1, borderColor: 'divider' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <DescriptionIcon color="primary" />
            <Typography variant="h6">{previewFileName}</Typography>
          </Box>
          <IconButton onClick={handleCloseFilePreview} size="small">
            <CloseIcon />
          </IconButton>
        </Box>

        <Box sx={{ p: 3, overflow: 'auto', height: 'calc(100% - 70px)' }}>
          {previewLoading ? (
            <Box display="flex" justifyContent="center" alignItems="center" height="200px">
              <CircularProgress />
            </Box>
          ) : previewFileContent ? (
            <Box
              sx={{
                '& h1': { fontSize: '2em', fontWeight: 600, mt: 3, mb: 2 },
                '& h2': { fontSize: '1.5em', fontWeight: 600, mt: 2.5, mb: 1.5 },
                '& h3': { fontSize: '1.25em', fontWeight: 600, mt: 2, mb: 1 },
                '& p': { mb: 1.5, lineHeight: 1.7 },
                '& code': {
                  backgroundColor: '#f5f5f5',
                  padding: '2px 6px',
                  borderRadius: '3px',
                  fontFamily: 'monospace',
                  fontSize: '0.9em'
                },
                '& pre': {
                  backgroundColor: '#f6f8fa',
                  padding: 2,
                  borderRadius: 1,
                  overflow: 'auto',
                  '& code': {
                    backgroundColor: 'transparent',
                    padding: 0
                  }
                },
                '& ul, & ol': { mb: 1.5, pl: 3 },
                '& li': { mb: 0.5 },
                '& blockquote': {
                  borderLeft: 4,
                  borderColor: 'divider',
                  pl: 2,
                  my: 2,
                  color: 'text.secondary'
                },
                '& table': {
                  borderCollapse: 'collapse',
                  width: '100%',
                  mb: 2,
                  '& th, & td': {
                    border: 1,
                    borderColor: 'divider',
                    p: 1,
                    textAlign: 'left'
                  },
                  '& th': { backgroundColor: 'action.hover' }
                },
                '& hr': { my: 3 },
                '& a': { color: 'primary.main', textDecoration: 'none', '&:hover': { textDecoration: 'underline' } }
              }}
            >
              <ReactMarkdown remarkPlugins={[remarkGfm]}>
                {previewFileContent}
              </ReactMarkdown>
            </Box>
          ) : (
            <Typography variant="body2" color="textSecondary">
              No content available
            </Typography>
          )}
        </Box>
      </Drawer>

      {/* Request Rework Dialog */}
      <Dialog
        open={openReworkDialog}
        onClose={handleCloseReworkDialog}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>Request Rework</DialogTitle>
        <DialogContent>
          <DialogContentText sx={{ mb: 2 }}>
            Request rework for task: <strong>{selectedTaskForRework?.id}</strong>
          </DialogContentText>
          <TextField
            autoFocus
            margin="dense"
            label="Issue Description"
            type="text"
            fullWidth
            variant="outlined"
            multiline
            rows={3}
            value={reworkForm.issue_description}
            onChange={handleReworkInputChange('issue_description')}
            placeholder="Describe the issue that makes this task require rework (e.g., game is not playable)"
            required
          />
          <TextField
            margin="dense"
            label="Additional Comments"
            type="text"
            fullWidth
            variant="outlined"
            multiline
            rows={2}
            value={reworkForm.additional_comments}
            onChange={handleReworkInputChange('additional_comments')}
            placeholder="Any additional comments for the developer..."
          />
          <FormControl fullWidth margin="dense">
            <InputLabel id="rework-priority-label">Priority</InputLabel>
            <Select
              labelId="rework-priority-label"
              label="Priority"
              value={reworkForm.priority}
              onChange={handleReworkInputChange('priority')}
            >
              <MenuItem value="low">Low</MenuItem>
              <MenuItem value="medium">Medium</MenuItem>
              <MenuItem value="high">High</MenuItem>
              <MenuItem value="critical">Critical</MenuItem>
            </Select>
          </FormControl>
        </DialogContent>
        <DialogActions>
          <Button onClick={handleCloseReworkDialog}>Cancel</Button>
          <Button
            onClick={handleReworkSubmit}
            variant="contained"
            startIcon={<RestartAltIcon />}
          >
            Submit Rework Request
          </Button>
        </DialogActions>
      </Dialog>

      {/* Artifact code browser: lists every file in results/<task> and shows
          its content; replaces the old single result.<ext> link that broke for
          multi-file trees. */}
      <Dialog open={!!codeView} onClose={() => setCodeView(null)} maxWidth="lg" fullWidth>
        <DialogTitle sx={{ pb: 1 }}>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 2 }}>
            <Typography variant="h6">
              Code: <Box component="span" sx={{ fontFamily: 'monospace', fontSize: 16 }}>{codeView?.dir}</Box>
            </Typography>
            <IconButton onClick={() => setCodeView(null)} size="small" aria-label="close">
              <CloseIcon />
            </IconButton>
          </Box>
        </DialogTitle>
        <DialogContent dividers>
          {codeView?.loading && (
            <Box display="flex" justifyContent="center" p={4}><CircularProgress /></Box>
          )}
          {codeView?.error && <Alert severity="warning" sx={{ mb: 1 }}>{codeView.error}</Alert>}
          {!codeView?.loading && (
            <Box sx={{ display: 'flex', gap: 2, minHeight: '50vh' }}>
              <Box sx={{ width: 260, flexShrink: 0, maxHeight: '60vh', overflow: 'auto',
                         borderRight: '1px solid', borderColor: 'divider', pr: 1 }}>
                {codeView?.files?.map(f => (
                  <Box
                    key={f.name}
                    onClick={() => loadFileContent(f)}
                    sx={{
                      px: 1, py: 0.75, cursor: 'pointer', borderRadius: 1,
                      bgcolor: codeView?.sel?.name === f.name ? 'action.selected' : 'transparent',
                      '&:hover': { bgcolor: 'action.hover' }
                    }}
                  >
                    <Typography variant="body2" sx={{ wordBreak: 'break-all' }}>{f.name}</Typography>
                    <Typography variant="caption" color="text.secondary">
                      {f.size > 1024 ? `${(f.size / 1024).toFixed(1)} KB` : `${f.size} B`}
                    </Typography>
                  </Box>
                ))}
                {codeView && !codeView.files?.length && !codeView.error && (
                  <Typography variant="body2" color="text.secondary">No files</Typography>
                )}
              </Box>
              <Box sx={{ flex: 1, minWidth: 0 }}>
                {codeView?.sel && (
                  <>
                    <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1 }}>
                      <Typography variant="subtitle2" sx={{ fontFamily: 'monospace' }}>
                        {codeView.sel.name}
                      </Typography>
                      <Box>
                        <Button size="small" startIcon={<CopyIcon />}
                          onClick={() => copyText(isImageFile(codeView.sel.name)
                            ? window.location.origin + codeView.sel.url
                            : codeView.content, 'file')}>
                          {isImageFile(codeView.sel.name) ? 'Copy link' : 'Copy'}
                        </Button>
                        <Button size="small" href={codeView.sel.url} target="_blank"
                          startIcon={<OpenInNewIcon />}>
                          Raw
                        </Button>
                      </Box>
                    </Box>
                    {isImageFile(codeView.sel.name) ? (
                      // <img> sandbox: svg scripts do not execute in img context
                      <Box sx={{ maxHeight: '55vh', overflow: 'auto', borderRadius: 1,
                                 border: '1px solid', borderColor: 'divider',
                                 bgcolor: 'grey.200', p: 1, textAlign: 'center' }}>
                        <Box component="img" src={codeView.sel.url} alt={codeView.sel.name}
                          sx={{ maxWidth: '100%', objectFit: 'contain' }} />
                      </Box>
                    ) : (
                    <Box component="pre" sx={{
                      m: 0, p: 2, fontSize: 12.5, lineHeight: 1.5,
                      bgcolor: 'grey.900', color: 'grey.100', borderRadius: 1,
                      maxHeight: '55vh', overflow: 'auto', whiteSpace: 'pre'
                    }}>
                      {codeView.content}
                    </Box>
                    )}
                  </>
                )}
              </Box>
            </Box>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setCodeView(null)}>Close</Button>
        </DialogActions>
      </Dialog>

      {/* Full task dialog: long descriptions are unreadable/uncopyable in the
          table cell (Tooltip truncates), so open them here with copy buttons. */}
      <Dialog open={!!detailTask} onClose={() => setDetailTask(null)} maxWidth="md" fullWidth>
        <DialogTitle sx={{ pb: 1 }}>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 2 }}>
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="h6" sx={{ wordBreak: 'break-word' }}>
                {detailTask?.title || detailTask?.id}
              </Typography>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, mt: 0.5 }}>
                <Typography variant="caption" color="text.secondary" sx={{ fontFamily: 'monospace' }}>
                  {detailTask?.id}
                </Typography>
                <IconButton size="small" onClick={() => copyText(detailTask?.id, 'task id')}
                  title="Copy task ID">
                  <CopyIcon fontSize="small" />
                </IconButton>
              </Box>
            </Box>
            <IconButton onClick={() => setDetailTask(null)} size="small" aria-label="close">
              <CloseIcon />
            </IconButton>
          </Box>
        </DialogTitle>
        <DialogContent dividers>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1 }}>
            <Typography variant="subtitle2">Description</Typography>
            <Button size="small" startIcon={<CopyIcon />}
              onClick={() => copyText(detailTask?.description, 'description')}>
              Copy
            </Button>
          </Box>
          <Box sx={{
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
            fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
            fontSize: 13,
            lineHeight: 1.5,
            bgcolor: 'grey.100',
            border: '1px solid',
            borderColor: 'divider',
            borderRadius: 1,
            p: 2,
            maxHeight: '55vh',
            overflow: 'auto'
          }}>
            {detailTask?.description || '(no description)'}
          </Box>
          {(() => {
            const cp = detailTask?.creation_params || {};
            const rows = [
              ['Продукт', cp.product_name ? `${cp.product_name} (#${cp.product_id})` : 'с нуля (без продукта)'],
              ['Deploy после сборки', cp.deploy ? 'да' : 'нет'],
              ['Язык / стек', cp.language || '—'],
              ['Framework', cp.framework || '—'],
              ['Нужен клиент', cp.requires_client ? 'да' : 'нет'],
              ['Картинки для UI', ({ generate: 'разрешена генерация', forbid: 'запрещена' })[cp.visual_assets] || 'на усмотрение кодера'],
              ['Зависит от', (cp.depends_on || []).join(', ') || '—'],
              ['Acceptance', cp.acceptance || '—'],
            ];
            // variant A: accepted work lands as a PR - give the reviewer the link
            if (detailTask?.pr_url) {
              rows.push(['Pull request', <Link href={detailTask.pr_url} target="_blank"
                rel="noreferrer">{detailTask.pr_url.replace('https://github.com/', '')}</Link>]);
            }
            return (
              <Box sx={{ mt: 2 }}>
                <Typography variant="subtitle2" gutterBottom>Параметры создания</Typography>
                <Table size="small">
                  <TableBody>
                    {rows.map(([k, v]) => (
                      <TableRow key={k}>
                        <TableCell sx={{ border: 0, pl: 0, color: 'text.secondary', width: 180 }}>{k}</TableCell>
                        <TableCell sx={{ border: 0, wordBreak: 'break-word' }}>{String(v)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Box>
            );
          })()}
          {detailTask?.id && <TaskAttachments taskId={detailTask.id} />}
          {(detailTask?.git_url || detailTask?.deployment_url) && (
            <Box sx={{ mt: 2, display: 'flex', flexDirection: 'column', gap: 1 }}>
              {[
                ['Result (git)', detailTask?.git_url],
                ['Deployment URL', detailTask?.deployment_url]
              ].filter(([, v]) => v).map(([label, value]) => (
                <Box key={label} sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <Typography variant="caption" color="text.secondary" sx={{ minWidth: 120 }}>
                    {label}
                  </Typography>
                  <Typography variant="body2" sx={{ wordBreak: 'break-all', flex: 1 }}>
                    {value}
                  </Typography>
                  <IconButton size="small" onClick={() => copyText(value, label)}
                    title={`Copy ${label}`}>
                    <CopyIcon fontSize="small" />
                  </IconButton>
                </Box>
              ))}
            </Box>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDetailTask(null)}>Close</Button>
        </DialogActions>
      </Dialog>
      <Dialog open={!!delTask} onClose={() => setDelTask(null)} maxWidth="xs" fullWidth>
        <DialogTitle>Удалить задачу безвозвратно?</DialogTitle>
        <DialogContent dividers>
          <Alert severity="error" sx={{ mb: 1 }}>
            Строка уйдёт в tasks_trash, рабочие файлы (/tmp, скриншоты) и
            results/{tidOf(delTask)} будут стёрты. Продукты (зеркала/GitHub) не пострадают.
          </Alert>
          <Typography variant="body2" sx={{ mb: 1 }}>
            Для подтверждения введите имя задачи: <b>{tidOf(delTask)}</b>
          </Typography>
          <TextField fullWidth size="small" value={delWord}
            onChange={e => setDelWord(e.target.value)} />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDelTask(null)}>Отмена</Button>
          <Button variant="contained" color="error"
            disabled={delWord !== tidOf(delTask)} onClick={doDelete}>
            Удалить
          </Button>
        </DialogActions>
      </Dialog>
    </Grid>
  );
};

export default TaskManagement;