import React, { useState, useEffect } from 'react';
import {
  Card,
  CardContent,
  Typography,
  Box,
  CircularProgress,
  Alert,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Paper,
  Chip,
  IconButton,
  Button,
  FormControl,
  InputLabel,
  Select,
  MenuItem,
  Grid,
  Link,
  Tooltip,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogContentText,
  DialogActions,
  List,
  ListItem,
  ListItemText,
  Snackbar
} from '@mui/material';
import {
  Launch as LaunchIcon,
  Refresh as RefreshIcon,
  Dns as ServerIcon,
  CheckCircle as CheckCircleIcon,
  Error as ErrorIcon,
  Warning as WarningIcon,
  PlayArrow as PlayIcon,
  Stop as StopIcon,
  Delete as DeleteIcon,
  Science as TestIcon,
  RestartAlt as RestartIcon,
  Inventory as ProductIcon,
  RocketLaunch as RocketIcon,
  SwapHoriz as MoveIcon
} from '@mui/icons-material';
import axios from 'axios';
import DeploymentTester from './DeploymentTester';
import TaskDetails from './TaskDetails';
import PageHeader from './PageHeader';

/** task_id cell: clickable (opens the task card) + tooltip with the task
 *  title, so an operator sees what every container is for. */
const TaskIdCell = ({ taskId, title, onOpen }) => {
  if (!taskId) return <Typography variant="body2" color="text.secondary">—</Typography>;
  return (
    <Tooltip title={title || 'задача не найдена в реестре'}>
      <Link
        component="button"
        variant="body2"
        underline="hover"
        sx={{ fontFamily: 'monospace' }}
        onClick={() => onOpen(taskId)}
      >
        {taskId}
      </Link>
    </Tooltip>
  );
};

const Deployments = () => {
  const [deployments, setDeployments] = useState([]);
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [statusFilter, setStatusFilter] = useState('all');
  const [testerFor, setTesterFor] = useState(null);
  const [detailsTaskId, setDetailsTaskId] = useState(null);
  const [stopAllOpen, setStopAllOpen] = useState(false);
  const [stopAllBusy, setStopAllBusy] = useState(false);
  const [productBusy, setProductBusy] = useState(null);
  const [deployBusy, setDeployBusy] = useState(null);
  // snackbar: {severity, text, taskId?} - taskId renders clickable -> TaskDetails
  const [notice, setNotice] = useState(null);

  const fetchDeployments = async (filter = 'all', silent = false) => {
    try {
      if (!silent) setLoading(true);
      if (!silent) setError(null);
      const response = await axios.get(`/api/deployments?status_filter=${filter}`);
      setDeployments(response.data || []);
    } catch (err) {
      if (!silent) setError('Failed to load deployments');
      console.error('Error loading deployments:', err);
      if (!silent) setDeployments([]);
    } finally {
      if (!silent) setLoading(false);
    }
  };

  const fetchProducts = async () => {
    try {
      const response = await axios.get('/api/products/runtimes');
      setProducts(response.data?.runtimes || []);
    } catch (err) {
      // section is additive: task deploys still render without it
      console.error('Error loading product runtimes:', err);
      setProducts([]);
    }
  };

  const refreshAll = () => {
    fetchDeployments(statusFilter);
    fetchProducts();
  };

  useEffect(() => {
    fetchDeployments(statusFilter);
  }, [statusFilter]);

  useEffect(() => {
    fetchProducts();
  }, []);

  // periodic refresh (~1 min): after a deploy task is created the section
  // picks up the new state ('deploy pending' -> container) without a manual click
  useEffect(() => {
    const t = setInterval(() => {
      fetchProducts();
      fetchDeployments(statusFilter, true);
    }, 60000);
    return () => clearInterval(t);
  }, [statusFilter]);

  const handleRefresh = () => {
    refreshAll();
  };

  // ------------------------------------------------ product runtime controls

  // action 'start' with forceNewPort = «Переехать на свободный порт»: the IT
  // Lead backend recreates the container on the nearest free PORT_POOL port
  // instead of coming up without PortBindings next to a foreign listener.
  const handleProductAction = async (product, action, forceNewPort = false) => {
    if (action === 'stop' &&
        !window.confirm(`Остановить продукт «${product.name}» (контейнер ${product.container})? Это продакшн: URL перестанет отвечать.`)) {
      return;
    }
    if (forceNewPort &&
        !window.confirm(
          `Переехать на свободный порт для «${product.name}»? ` +
          `Контейнер ${product.container} будет пересоздан на порту из пула ` +
          'PORT_POOL, адрес продукта изменится.')) {
      return;
    }
    setProductBusy(product.product_id);
    try {
      await axios.post(`/api/products/${product.product_id}/runtime/${action}`,
                       forceNewPort ? { force_new_port: true } : {});
      fetchProducts();
    } catch (err) {
      console.error(`Error ${action}ning product:`, err);
      alert(`Не удалось ${action === 'stop' ? 'остановить' : action === 'start' ? 'запустить' : 'перезапустить'} продукт: ${err.response?.data?.detail || 'Unknown error'}`);
    } finally {
      setProductBusy(null);
    }
  };

  // «Задеплоить»: creates a deploy task for a product without a container.
  // The pipeline adds the Dockerfile and raises the container; the section
  // then refreshes (periodic + immediate) and shows 'deploy pending'.
  const handleDeployProduct = async (product) => {
    if (!window.confirm(
        `Создать задачу-деплой продукта ${product.name}? ` +
        'Конвейер добавит Dockerfile и поднимет контейнер')) {
      return;
    }
    setDeployBusy(product.product_id);
    try {
      const res = await axios.post(`/api/products/${product.product_id}/deploy`);
      const taskId = res.data?.task_id;
      setNotice({
        severity: 'success',
        taskId,
        text: taskId ? 'создана, следите во вкладке Tasks' : '',
      });
      fetchProducts();
    } catch (err) {
      setNotice({
        severity: 'error',
        text: err.response?.data?.detail || 'Не удалось создать задачу-деплой',
      });
    } finally {
      setDeployBusy(null);
    }
  };

  // a container that exists and is up: 'degraded' counts - stop/restart must
  // stay available, the incident was exactly a restart of a degraded product
  const isLive = (status) => status === 'running' || status === 'degraded';

  const productStatusMeta = (status) => {
    switch (status) {
      case 'running':
        return { label: 'running', color: 'success' };
      case 'degraded':
        // container is up but its port is not bound / does not answer:
        // never shown as the false 'running'
        return { label: 'degraded', color: 'warning' };
      case 'exited':
        return { label: 'exited', color: 'error' };
      default:
        return { label: 'не деплоился', color: 'default' };
    }
  };

  // ------------------------------------- stop-all-except-products (task rows)

  // containers owned by products: never touched by "stop all"
  const productContainers = new Set(
    products.map((p) => p.container).filter(Boolean)
  );

  const isTestDeploy = (d) => {
    const name = (d.container_id || `deploy-${d.task_id || ''}`).toLowerCase();
    return name.startsWith('deploy-test-') || String(d.task_id || '').startsWith('test-');
  };

  const stopAllCandidates = deployments.filter((d) => {
    if (d.status !== 'running' || !d.task_id) return false;
    if (isTestDeploy(d)) return false;
    const derived = `deploy-${String(d.task_id).toLowerCase()}`;
    return !productContainers.has(d.container_id) &&
           !productContainers.has(derived);
  });

  const handleStopAllExceptProducts = async () => {
    setStopAllBusy(true);
    let stopped = 0;
    const failures = [];
    for (const d of stopAllCandidates) {
      try {
        await axios.post(`/api/deployments/${d.task_id}/stop`);
        stopped += 1;
      } catch (err) {
        failures.push(d.task_id);
      }
    }
    setStopAllBusy(false);
    setStopAllOpen(false);
    refreshAll();
    if (failures.length) {
      alert(`Остановлено ${stopped}, не удалось: ${failures.join(', ')}`);
    }
  };

  // ------------------------------------------------- existing task controls

  const handleStartDeployment = async (taskId) => {
    try {
      await axios.post(`/api/deployments/${taskId}/start`);
      alert(`Deployment ${taskId} started successfully`);
      fetchDeployments(statusFilter);
    } catch (err) {
      console.error("Error starting deployment:", err);
      alert(`Failed to start deployment: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const handleStopDeployment = async (taskId) => {
    if (!window.confirm(`Stop deployment ${taskId}?`)) return;
    try {
      await axios.post(`/api/deployments/${taskId}/stop`);
      alert(`Deployment ${taskId} stopped successfully`);
      fetchDeployments(statusFilter);
    } catch (err) {
      console.error("Error stopping deployment:", err);
      alert(`Failed to stop deployment: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const handleDeleteDeployment = async (taskId) => {
    if (!window.confirm(`Delete deployment ${taskId}? This action cannot be undone.`)) return;
    try {
      await axios.delete(`/api/deployments/${taskId}`);
      alert(`Deployment ${taskId} deleted successfully`);
      fetchDeployments(statusFilter);
    } catch (err) {
      console.error("Error deleting deployment:", err);
      alert(`Failed to delete deployment: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const getStatusIcon = (status) => {
    switch (status?.toLowerCase()) {
      case 'running':
        return <CheckCircleIcon color="success" fontSize="small" />;
      case 'stopped':
        return <ErrorIcon color="error" fontSize="small" />;
      case 'pending':
        return <WarningIcon color="warning" fontSize="small" />;
      default:
        return <ServerIcon color="action" fontSize="small" />;
    }
  };

  const getStatusColor = (status) => {
    switch (status?.toLowerCase()) {
      case 'running':
        return 'success';
      case 'stopped':
        return 'error';
      case 'pending':
        return 'warning';
      default:
        return 'default';
    }
  };

  const openDeployment = (url) => {
    if (url) {
      window.open(url, '_blank');
    }
  };

  if (loading) {
    return (
      <Box display="flex" justifyContent="center" alignItems="center" minHeight="400px">
        <CircularProgress />
      </Box>
    );
  }

  return (
    <>
      {/* unified header: title left, actions right (same pattern as Tasks) */}
      <PageHeader title="Deployments">
        <FormControl size="small" sx={{ minWidth: 150 }}>
          <InputLabel>Status</InputLabel>
          <Select
            value={statusFilter}
            label="Status"
            onChange={(e) => setStatusFilter(e.target.value)}
          >
            <MenuItem value="all">All</MenuItem>
            <MenuItem value="running">Running</MenuItem>
            <MenuItem value="stopped">Stopped</MenuItem>
          </Select>
        </FormControl>
        <Button
          variant="outlined"
          startIcon={<RefreshIcon />}
          onClick={handleRefresh}
        >
          Refresh
        </Button>
      </PageHeader>

      {/* Error Alert */}
      {error && (
        <Alert severity="error" sx={{ mb: 3 }}>
          {error}
        </Alert>
      )}

      {/* ==================== Products: stable, operator-safe ==================== */}
      <Typography variant="h6" gutterBottom sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
        <ProductIcon /> Продукты
      </Typography>
      {products.length === 0 ? (
        <Alert severity="info" sx={{ mb: 3 }}>
          Продуктов с задеплоенным контейнером пока нет.
        </Alert>
      ) : (
        <TableContainer component={Paper} sx={{ mb: 4 }}>
          <Table>
            <TableHead>
              <TableRow>
                <TableCell>Продукт</TableCell>
                <TableCell>Статус</TableCell>
                <TableCell>Стабильный URL</TableCell>
                <TableCell>Контейнер</TableCell>
                <TableCell>Порт</TableCell>
                <TableCell>Последняя задача</TableCell>
                <TableCell>Управление</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {products.map((p) => {
                const meta = productStatusMeta(p.status);
                const busy = productBusy === p.product_id;
                return (
                  <TableRow key={p.product_id} hover>
                    <TableCell>
                      <Typography variant="body2" fontWeight={600}>{p.name}</Typography>
                    </TableCell>
                    <TableCell>
                      <Box sx={{ display: 'flex', gap: 0.5, alignItems: 'center' }}>
                        <Tooltip title={p.status === 'degraded'
                          ? (p.reason || 'контейнер запущен, но порт не отвечает')
                          : ''}>
                          <span>
                            <Chip
                              icon={p.status === 'running' ? <CheckCircleIcon />
                                : p.status === 'degraded' ? <WarningIcon />
                                : p.deploy_pending ? <WarningIcon /> : <ErrorIcon />}
                              label={meta.label}
                              color={p.status !== 'running' && p.deploy_pending ? 'warning' : meta.color}
                              size="small"
                            />
                          </span>
                        </Tooltip>
                        {p.deploy_pending && (
                          <Chip label="deploy pending" size="small" color="info"
                            variant="outlined" />
                        )}
                      </Box>
                    </TableCell>
                    <TableCell>
                      {p.url ? (
                        <Link href={p.url} target="_blank" rel="noopener noreferrer"
                          sx={{ fontSize: '0.875rem' }}>
                          {p.url}
                        </Link>
                      ) : (
                        <Typography variant="body2" color="text.secondary">N/A</Typography>
                      )}
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary"
                        sx={{ fontFamily: 'monospace' }}>
                        {p.container || '—'}
                      </Typography>
                    </TableCell>
                    <TableCell>{p.port || '—'}</TableCell>
                    <TableCell>
                      <TaskIdCell taskId={p.task_id} title={p.title}
                        onOpen={setDetailsTaskId} />
                    </TableCell>
                    <TableCell>
                      <Box sx={{ display: 'flex', gap: 0.5, alignItems: 'center' }}>
                        {!p.container && (
                          <Button
                            size="small"
                            variant="outlined"
                            color="primary"
                            startIcon={deployBusy === p.product_id
                              ? <CircularProgress size={14} /> : <RocketIcon />}
                            disabled={deployBusy === p.product_id}
                            onClick={() => handleDeployProduct(p)}
                            title="Создать задачу-деплой: конвейер добавит Dockerfile и поднимет контейнер"
                          >
                            Задеплоить
                          </Button>
                        )}
                        <IconButton
                          size="small"
                          color="success"
                          disabled={busy || p.status === 'running' || !p.container}
                          onClick={() => handleProductAction(p, 'start')}
                          title="Запустить продукт"
                        >
                          <PlayIcon />
                        </IconButton>
                        <IconButton
                          size="small"
                          color="warning"
                          disabled={busy || !isLive(p.status) || !p.container}
                          onClick={() => handleProductAction(p, 'stop')}
                          title="Остановить продукт"
                        >
                          <StopIcon />
                        </IconButton>
                        <IconButton
                          size="small"
                          color="primary"
                          disabled={busy || !isLive(p.status) || !p.container}
                          onClick={() => handleProductAction(p, 'restart')}
                          title="Перезапустить продукт (занятый порт переезжает сам)"
                        >
                          <RestartIcon />
                        </IconButton>
                        {p.status === 'degraded' && (
                          <Button
                            size="small"
                            variant="outlined"
                            color="warning"
                            startIcon={busy ? <CircularProgress size={14} /> : <MoveIcon />}
                            disabled={busy}
                            onClick={() => handleProductAction(p, 'start', true)}
                            title={p.reason
                              || 'контейнер запущен, но порт не привязан / не отвечает'}
                          >
                            Переехать на свободный порт
                          </Button>
                        )}
                      </Box>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {/* ==================== Task deploys (previous table) ==================== */}
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 2 }}>
        <Typography variant="h6">Задачные деплои</Typography>
        <Tooltip title={stopAllCandidates.length
          ? 'Остановить запущенные контейнеры задач, кроме продуктовых (test-* не трогает)'
          : 'Нечего останавливать'}>
          <span>
            <Button
              variant="outlined"
              color="error"
              startIcon={<StopIcon />}
              disabled={stopAllCandidates.length === 0}
              onClick={() => setStopAllOpen(true)}
            >
              Остановить всё, кроме продуктов
            </Button>
          </span>
        </Tooltip>
      </Box>

      {/* Summary Cards */}
      <Grid container spacing={2} mb={3}>
        <Grid item xs={12} sm={4}>
          <Card>
            <CardContent>
              <Box display="flex" alignItems="center" gap={1}>
                <CheckCircleIcon color="success" />
                <Typography variant="h6">
                  {deployments.filter(d => d.status === 'running').length}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  Running
                </Typography>
              </Box>
            </CardContent>
          </Card>
        </Grid>
        <Grid item xs={12} sm={4}>
          <Card>
            <CardContent>
              <Box display="flex" alignItems="center" gap={1}>
                <ErrorIcon color="error" />
                <Typography variant="h6">
                  {deployments.filter(d => d.status === 'stopped').length}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  Stopped
                </Typography>
              </Box>
            </CardContent>
          </Card>
        </Grid>
        <Grid item xs={12} sm={4}>
          <Card>
            <CardContent>
              <Box display="flex" alignItems="center" gap={1}>
                <ServerIcon color="action" />
                <Typography variant="h6">
                  {deployments.length}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  Total
                </Typography>
              </Box>
            </CardContent>
          </Card>
        </Grid>
      </Grid>

      {/* Deployments Table */}
      {deployments.length === 0 ? (
        <Alert severity="info">
          No deployments found. Deploy a task to see it here.
        </Alert>
      ) : (
        <TableContainer component={Paper}>
          <Table>
            <TableHead>
              <TableRow>
                <TableCell>Task ID</TableCell>
                <TableCell>Status</TableCell>
                <TableCell>Deployment URL</TableCell>
                <TableCell>Host Port</TableCell>
                <TableCell>Container Port</TableCell>
                <TableCell>Docker Image</TableCell>
                <TableCell>Created At</TableCell>
                <TableCell>Actions</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {deployments.map((deployment, index) => (
                <TableRow key={deployment.task_id || index} hover>
                  <TableCell>
                    <TaskIdCell taskId={deployment.task_id}
                      title={deployment.title} onOpen={setDetailsTaskId} />
                  </TableCell>
                  <TableCell>
                    <Chip
                      icon={getStatusIcon(deployment.status)}
                      label={deployment.status || 'unknown'}
                      color={getStatusColor(deployment.status)}
                      size="small"
                    />
                  </TableCell>
                  <TableCell>
                    {deployment.deployment_url ? (
                      <Link
                        href={deployment.deployment_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        sx={{ fontSize: '0.875rem' }}
                      >
                        {deployment.deployment_url}
                      </Link>
                    ) : (
                      <Typography variant="body2" color="text.secondary">
                        N/A
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>{deployment.host_port || 'N/A'}</TableCell>
                  <TableCell>{deployment.container_port || 'N/A'}</TableCell>
                  <TableCell>
                    <Typography variant="body2" color="text.secondary" noWrap sx={{ maxWidth: 150 }}>
                      {deployment.docker_image || 'N/A'}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography variant="body2" color="text.secondary">
                      {deployment.created_at 
                        ? new Date(deployment.created_at).toLocaleString()
                        : 'N/A'}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Box sx={{ display: 'flex', gap: 0.5 }}>
                      <IconButton
                        size="small"
                        color="primary"
                        onClick={() => openDeployment(deployment.deployment_url)}
                        disabled={!deployment.deployment_url}
                        title="Open deployed application"
                      >
                        <LaunchIcon />
                      </IconButton>
                      <IconButton
                        size="small"
                        color="secondary"
                        onClick={() => setTesterFor(deployment)}
                        disabled={!deployment.deployment_url}
                        title="Test deployment (MCP/OpenAPI/raw)"
                      >
                        <TestIcon />
                      </IconButton>
                      {deployment.status === 'stopped' && (
                        <IconButton
                          size="small"
                          color="success"
                          onClick={() => handleStartDeployment(deployment.task_id)}
                          title="Start deployment"
                        >
                          <PlayIcon />
                        </IconButton>
                      )}
                      {deployment.status === 'running' && (
                        <IconButton
                          size="small"
                          color="warning"
                          onClick={() => handleStopDeployment(deployment.task_id)}
                          title="Stop deployment"
                        >
                          <StopIcon />
                        </IconButton>
                      )}
                      <IconButton
                        size="small"
                        color="error"
                        onClick={() => handleDeleteDeployment(deployment.task_id)}
                        title="Delete deployment"
                      >
                        <DeleteIcon />
                      </IconButton>
                    </Box>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {/* Stop-all-except-products confirmation: the operator sees exactly
          which task containers will be stopped before anything happens. */}
      <Dialog open={stopAllOpen} onClose={() => setStopAllOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>Остановить всё, кроме продуктов?</DialogTitle>
        <DialogContent dividers>
          <DialogContentText sx={{ mb: 1 }}>
            Будут остановлены {stopAllCandidates.length} контейнеров задач
            (продуктовые и test-* не пострадают):
          </DialogContentText>
          <List dense sx={{ maxHeight: 260, overflow: 'auto' }}>
            {stopAllCandidates.map((d) => (
              <ListItem key={d.task_id} disableGutters>
                <ListItemText
                  primary={d.task_id}
                  secondary={d.title || undefined}
                  primaryTypographyProps={{ fontFamily: 'monospace', fontSize: 13 }}
                />
              </ListItem>
            ))}
          </List>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setStopAllOpen(false)} disabled={stopAllBusy}>Отмена</Button>
          <Button
            color="error"
            variant="contained"
            onClick={handleStopAllExceptProducts}
            disabled={stopAllBusy}
            startIcon={stopAllBusy ? <CircularProgress size={16} color="inherit" /> : <StopIcon />}
          >
            {stopAllBusy ? 'Останавливаю…' : `Остановить (${stopAllCandidates.length})`}
          </Button>
        </DialogActions>
      </Dialog>

      <DeploymentTester open={!!testerFor} onClose={() => setTesterFor(null)} deployment={testerFor} />
      <TaskDetails taskId={detailsTaskId} onClose={() => setDetailsTaskId(null)} />

      {/* result of «Задеплоить»: task id is clickable -> TaskDetails */}
      <Snackbar
        open={!!notice}
        autoHideDuration={9000}
        onClose={() => setNotice(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}
      >
        <Alert
          severity={notice?.severity || 'success'}
          variant="filled"
          onClose={() => setNotice(null)}
          sx={{ alignItems: 'center' }}
        >
          {notice?.taskId ? (
            <>Задача{' '}
              <Link
                component="button"
                underline="always"
                sx={{ fontFamily: 'monospace', color: 'inherit', mx: 0.5 }}
                onClick={() => { setDetailsTaskId(notice.taskId); setNotice(null); }}
              >
                {notice.taskId}
              </Link>
              {notice.text}
            </>
          ) : (notice?.text || '')}
        </Alert>
      </Snackbar>
    </>
  );
};

export default Deployments;
