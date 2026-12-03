import React, { useState, useEffect } from 'react';
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Box,
  Chip,
  Typography,
  CircularProgress,
  Alert,
  Divider
} from '@mui/material';
import axios from 'axios';

/**
 * Task card dialog: opened from the Deployments tab when a task_id is clicked
 * (and reusable anywhere a task_id needs to be explained). Reads the existing
 * GET /api/tasks/{task_id}/history endpoint.
 */
const TaskDetails = ({ open, taskId, onClose }) => {
  const [task, setTask] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!open || !taskId) return;
    let cancelled = false;
    (async () => {
      try {
        setLoading(true);
        setError(null);
        const res = await axios.get(`/api/tasks/${taskId}/history`);
        if (!cancelled) setTask(res.data || null);
      } catch (err) {
        if (!cancelled) {
          setError('Не удалось загрузить задачу');
          setTask(null);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [open, taskId]);

  const row = (label, value) => (
    <Box display="flex" gap={1} alignItems="baseline">
      <Typography variant="body2" color="text.secondary" sx={{ minWidth: 130 }}>
        {label}
      </Typography>
      <Typography variant="body2" sx={{ fontFamily: label === 'Task ID' ? 'monospace' : undefined }}>
        {value || '—'}
      </Typography>
    </Box>
  );

  const activity = (task?.activity || []).slice(-8).reverse();

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ pb: 1 }}>
        {task?.title ? task.title : 'Задача'}
        {taskId && (
          <Typography variant="caption" color="text.secondary" sx={{ ml: 1, fontFamily: 'monospace' }}>
            {taskId}
          </Typography>
        )}
      </DialogTitle>
      <DialogContent dividers>
        {loading && (
          <Box display="flex" justifyContent="center" py={4}>
            <CircularProgress size={28} />
          </Box>
        )}
        {error && !loading && <Alert severity="error">{error}</Alert>}
        {task && !loading && (
          <Box display="flex" flexDirection="column" gap={0.75}>
            {row('Task ID', task.task_id)}
            <Box display="flex" gap={1} alignItems="center">
              <Typography variant="body2" color="text.secondary" sx={{ minWidth: 130 }}>
                Статус
              </Typography>
              <Chip size="small" label={task.current_status || 'unknown'}
                    color={task.current_status === 'done' ? 'success'
                      : task.current_status === 'failed' ? 'error' : 'default'} />
            </Box>
            {row('Submitter', `${task.submitter || '—'} (${task.submitter_type || '—'})`)}
            {row('Assigned to', task.assigned_to)}
            {row('Created', task.created_at ? new Date(task.created_at).toLocaleString() : '')}
            {row('Updated', task.updated_at ? new Date(task.updated_at).toLocaleString() : '')}
            <Divider sx={{ my: 1 }} />
            <Typography variant="subtitle2" gutterBottom>
              Последние события
            </Typography>
            {activity.length === 0 ? (
              <Typography variant="body2" color="text.secondary">
                История событий пуста
              </Typography>
            ) : (
              activity.map((a, i) => (
                <Box key={i} display="flex" gap={1} alignItems="baseline">
                  <Typography variant="caption" color="text.secondary" sx={{ minWidth: 150 }}>
                    {a.timestamp ? new Date(a.timestamp).toLocaleString() : ''}
                  </Typography>
                  <Typography variant="body2">
                    {a.event}{a.agent ? ` — ${a.agent}` : ''}
                    {a.detail ? `: ${String(a.detail).slice(0, 160)}` : ''}
                  </Typography>
                </Box>
              ))
            )}
          </Box>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Закрыть</Button>
      </DialogActions>
    </Dialog>
  );
};

export default TaskDetails;
