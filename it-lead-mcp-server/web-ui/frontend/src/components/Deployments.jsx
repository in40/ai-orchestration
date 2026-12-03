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
  Tooltip
} from '@mui/material';
import {
  Launch as LaunchIcon,
  Refresh as RefreshIcon,
  RestartAlt as RestartIcon,
  Dns as ServerIcon,
  CheckCircle as CheckCircleIcon,
  Error as ErrorIcon,
  Warning as WarningIcon,
  PlayArrow as PlayIcon,
  Stop as StopIcon,
  Delete as DeleteIcon,
  Science as TestIcon,
  StopCircle as StopAllIcon,
  Inventory as ProductIcon
} from '@mui/icons-material';
import axios from 'axios';
import DeploymentTester from './DeploymentTester';
import PageHeader from './PageHeader';
import TaskDetails from './TaskDetails';

const Deployments = () => {
  const [deployments, setDeployments] = useState([]);
  const [products, setProducts] = useState([]);
  const [productsError, setProductsError] = useState(null);
  const [taskDetails, setTaskDetails] = useState(null); // task_id of the open card
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [statusFilter, setStatusFilter] = useState('all');
  const [testerFor, setTesterFor] = useState(null);

  const fetchDeployments = async (filter = 'all') => {
    try {
      setLoading(true);
      setError(null);
      const response = await axios.get(`/api/deployments?status_filter=${filter}`);
      setDeployments(response.data || []);
    } catch (err) {
      setError('Failed to load deployments');
      console.error('Error loading deployments:', err);
      setDeployments([]);
    } finally {
      setLoading(false);
    }
  };

  const fetchProducts = async () => {
    try {
      const response = await axios.get('/api/products/runtimes');
      setProducts(response.data || []);
      setProductsError(null);
    } catch (err) {
      // 503 = registry DB unreachable: the section explains itself, the rest
      // of the tab keeps working
      setProducts([]);
      setProductsError(err.response?.data?.detail || 'Не удалось загрузить продукты');
    }
  };

  useEffect(() => {
    fetchDeployments(statusFilter);
  }, [statusFilter]);

  useEffect(() => {
    fetchProducts();
  }, []);

  const refreshAll = () => {
    fetchDeployments(statusFilter);
    fetchProducts();
  };

  const handleRefresh = () => {
    refreshAll();
  };

  const handleRuntimeAction = async (product, action) => {
    const label = { start: 'Запустить', stop: 'Остановить', restart: 'Перезапустить' }[action];
    if (action === 'stop' &&
        !window.confirm(`Остановить продукт «${product.name}» (контейнер ${product.container})?`)) {
      return;
    }
    try {
      await axios.post(`/api/products/${product.product_id}/runtime/${action}`);
      fetchProducts();
      fetchDeployments(statusFilter);
    } catch (err) {
      console.error(`Error ${action}ing product runtime:`, err);
      alert(`${label} не удалось: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  // containers the "stop all" button would stop: running task deploys that are
  // not a product runtime; test-* containers are never touched (backend agrees)
  const stoppableContainers = () =>
    deployments.filter((d) => {
      const name = String(d.container_id || `deploy-${d.task_id}`).toLowerCase();
      return d.status === 'running' && !d.is_product && !name.includes('test-');
    });

  const handleStopAllExceptProducts = async () => {
    const stoppable = stoppableContainers();
    if (stoppable.length === 0) {
      alert('Нечего останавливать: все запущенные задачные деплои уже остановлены или являются продуктами.');
      return;
    }
    const list = stoppable
      .map((d) => `• ${d.container_id || `deploy-${d.task_id}`} (${d.task_title || d.task_id})`)
      .join('\n');
    if (!window.confirm(
      `Остановить все задачные деплои, кроме продуктов? Будут остановлены:\n${list}`)) {
      return;
    }
    try {
      const res = await axios.post('/api/deployments/stop-all-except-products');
      alert(`Остановлено контейнеров: ${res.data?.count ?? 0}`);
      refreshAll();
    } catch (err) {
      console.error('Error stopping non-product deployments:', err);
      alert(`Failed to stop deployments: ${err.response?.data?.detail || 'Unknown error'}`);
    }
  };

  const getRuntimeStatusColor = (status) => {
    switch (status) {
      case 'running': return 'success';
      case 'exited': return 'error';
      case 'none': return 'default';
      default: return 'warning';
    }
  };

  const getRuntimeStatusLabel = (status) => {
    switch (status) {
      case 'running': return 'running';
      case 'exited': return 'exited';
      case 'none': return 'не деплоился';
      default: return status || 'unknown';
    }
  };

  // task_id rendered as a link to the task card, with the task title tooltip
  const taskIdCell = (taskId, title) => (
    <Tooltip title={title || 'задача'}>
      <Link
        component="button"
        type="button"
        underline="hover"
        onClick={() => setTaskDetails(taskId)}
        sx={{ fontFamily: 'monospace', fontSize: '0.875rem', textAlign: 'left' }}
      >
        {taskId || '—'}
      </Link>
    </Tooltip>
  );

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
          color="error"
          startIcon={<StopAllIcon />}
          onClick={handleStopAllExceptProducts}
        >
          Остановить всё, кроме продуктов
        </Button>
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

      {/* ------------------------------------------------------- Products section */}
      <Typography variant="h6" sx={{ mb: 1, display: 'flex', alignItems: 'center', gap: 1 }}>
        <ProductIcon color="action" /> Продукты
      </Typography>
      {productsError && (
        <Alert severity="warning" sx={{ mb: 2 }}>{productsError}</Alert>
      )}
      {products.length === 0 && !productsError ? (
        <Alert severity="info" sx={{ mb: 3 }}>
          Продуктов с задеплоенным рантаймом пока нет.
        </Alert>
      ) : products.length > 0 && (
        <TableContainer component={Paper} sx={{ mb: 4 }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Продукт</TableCell>
                <TableCell>Статус</TableCell>
                <TableCell>URL</TableCell>
                <TableCell>Последняя задача</TableCell>
                <TableCell>Контейнер</TableCell>
                <TableCell>Действия</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {products.map((p) => (
                <TableRow key={p.product_id} hover>
                  <TableCell>
                    <Typography variant="body2" fontWeight={600}>{p.name}</Typography>
                  </TableCell>
                  <TableCell>
                    <Chip
                      size="small"
                      label={getRuntimeStatusLabel(p.status)}
                      color={getRuntimeStatusColor(p.status)}
                    />
                  </TableCell>
                  <TableCell>
                    {p.url ? (
                      <Link href={p.url} target="_blank" rel="noopener noreferrer"
                            sx={{ fontSize: '0.875rem' }}>
                        {p.url}
                      </Link>
                    ) : (
                      <Typography variant="body2" color="text.secondary">—</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    {p.task_id ? taskIdCell(p.task_id, p.task_title) : (
                      <Typography variant="body2" color="text.secondary">—</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography variant="body2" color="text.secondary" fontFamily="monospace"
                                noWrap sx={{ maxWidth: 200 }}>
                      {p.container || '—'}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Box sx={{ display: 'flex', gap: 0.5 }}>
                      <IconButton
                        size="small"
                        color="success"
                        onClick={() => handleRuntimeAction(p, 'start')}
                        disabled={!p.container || p.status === 'running'}
                        title="Запустить продукт"
                      >
                        <PlayIcon />
                      </IconButton>
                      <IconButton
                        size="small"
                        color="warning"
                        onClick={() => handleRuntimeAction(p, 'stop')}
                        disabled={!p.container || p.status !== 'running'}
                        title="Остановить продукт"
                      >
                        <StopIcon />
                      </IconButton>
                      <IconButton
                        size="small"
                        color="primary"
                        onClick={() => handleRuntimeAction(p, 'restart')}
                        disabled={!p.container}
                        title="Перезапустить продукт"
                      >
                        <RestartIcon />
                      </IconButton>
                    </Box>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {/* Summary Cards */}
      <Typography variant="h6" sx={{ mb: 1 }}>Задачные деплои</Typography>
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
                    {taskIdCell(deployment.task_id, deployment.task_title)}
                    {deployment.is_product && (
                      <Tooltip title="Этот контейнер — рантайм продукта (см. секцию «Продукты»)">
                        <Chip size="small" label="продукт" color="primary"
                              variant="outlined" sx={{ ml: 1, height: 20 }} />
                      </Tooltip>
                    )}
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

      <DeploymentTester open={!!testerFor} onClose={() => setTesterFor(null)} deployment={testerFor} />

      {/* task card: opened from any task_id link on this tab */}
      <TaskDetails open={!!taskDetails} taskId={taskDetails} onClose={() => setTaskDetails(null)} />
    </>
  );
};

export default Deployments;
