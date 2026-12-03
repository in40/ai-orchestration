import React, { useState, useEffect } from 'react';
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Box,
  Typography,
  IconButton,
  Chip,
  Link,
  CircularProgress,
  Alert
} from '@mui/material';
import { Close as CloseIcon } from '@mui/icons-material';
import axios from 'axios';

/**
 * Task card dialog (shared): opened from the Deployments tab when an operator
 * clicks a task_id - the same "what is this container for" question the task
 * list answers. Fetches /api/tasks and picks the row by id (no single-task
 * endpoint exists; the list is already the source for TaskManagement).
 */
const TaskDetails = ({ taskId, onClose }) => {
  const [task, setTask] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!taskId) {
      setTask(null);
      return;
    }
    let alive = true;
    (async () => {
      try {
        setLoading(true);
        setError(null);
        const res = await axios.get('/api/tasks');
        const found = (res.data || []).find(
          (t) => (t.task_id || t.id) === taskId);
        if (alive) {
          setTask(found || null);
          if (!found) setError(`Задача ${taskId} не найдена в реестре`);
        }
      } catch (err) {
        if (alive) setError('Не удалось загрузить задачу');
        console.error('TaskDetails load failed:', err);
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => { alive = false; };
  }, [taskId]);

  const rows = task ? [
    ['Статус', task.status],
    ['Исполнитель', task.assigned_to],
    ['Приоритет', task.priority],
    ['Создана', task.created_at
      ? new Date(task.created_at).toLocaleString() : '—'],
    ['Result (git)', task.git_url],
    ['Deployment URL', task.deployment_url]
  ].filter(([, v]) => v) : [];

  return (
    <Dialog open={!!taskId} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ pb: 1 }}>
        <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 2 }}>
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="h6" sx={{ wordBreak: 'break-word' }}>
              {task?.title || taskId}
            </Typography>
            <Typography variant="caption" color="text.secondary"
              sx={{ fontFamily: 'monospace' }}>
              {taskId}
            </Typography>
          </Box>
          <IconButton onClick={onClose} size="small" aria-label="close">
            <CloseIcon />
          </IconButton>
        </Box>
      </DialogTitle>
      <DialogContent dividers>
        {loading && <CircularProgress size={28} />}
        {error && !loading && <Alert severity="info" sx={{ mb: 1 }}>{error}</Alert>}
        {task && !loading && (
          <>
            <Typography variant="subtitle2" gutterBottom>Описание</Typography>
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
              maxHeight: '40vh',
              overflow: 'auto'
            }}>
              {task.description || '(нет описания)'}
            </Box>
            <Box sx={{ mt: 2, display: 'flex', flexDirection: 'column', gap: 0.75 }}>
              {rows.map(([k, v]) => (
                <Box key={k} sx={{ display: 'flex', gap: 1, alignItems: 'baseline' }}>
                  <Typography variant="caption" color="text.secondary"
                    sx={{ minWidth: 150 }}>
                    {k}
                  </Typography>
                  {typeof v === 'string' && v.startsWith('http') ? (
                    <Link href={v} target="_blank" rel="noreferrer"
                      sx={{ wordBreak: 'break-all', fontSize: 13 }}>
                      {v}
                    </Link>
                  ) : k === 'Статус' ? (
                    <Chip label={String(v)} size="small" />
                  ) : (
                    <Typography variant="body2" sx={{ wordBreak: 'break-all' }}>
                      {String(v)}
                    </Typography>
                  )}
                </Box>
              ))}
            </Box>
          </>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Закрыть</Button>
      </DialogActions>
    </Dialog>
  );
};

export default TaskDetails;
