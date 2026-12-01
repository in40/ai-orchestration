import React, { useState, useEffect } from 'react';
import {
  Card,
  CardContent,
  Typography,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  TextField,
  FormControl,
  InputLabel,
  Select,
  MenuItem,
  Checkbox,
  FormControlLabel,
  ListItemText,
  FormHelperText,
  Accordion,
  AccordionSummary,
  AccordionDetails,
  Divider
} from '@mui/material';
import {
  Add as AddIcon,
  ExpandMore as ExpandMoreIcon,
  SmartToy as SmartToyIcon,
  Route as RouteIcon,
  Code as CodeIcon,
  DocumentScanner as DocumentIcon,
  Schedule as ScheduleIcon,
  AttachFile as AttachFileIcon
} from '@mui/icons-material';

const AddTaskForm = ({ 
  open, 
  onClose, 
  onSubmit, 
  agents 
}) => {
  const [taskData, setTaskData] = useState({
    title: '',
    description: '',
    assignee: 'IT Lead', // Default to IT Lead for intelligent routing
    priority: 'medium',
    dueDate: '',
    tags: [],
    attachments: [],
    context: {},
    dependencies: [],
    deployAfterImplementation: false, // Deployment option
    requiresClient: false // generate a verification client alongside the service
  });

  const [errors, setErrors] = useState({});
  const [expandedSections, setExpandedSections] = useState({
    basic: true,
    routing: false,
    metadata: false
  });
  const [availableAgents, setAvailableAgents] = useState([]);
  const [products, setProducts] = useState([]);
  useEffect(() => {
    fetch('/api/products').then(r => r.json())
      .then(d => setProducts(d.products || [])).catch(() => {});
  }, []);

  useEffect(() => {
    if (agents && agents.length > 0) {
      // Filter and sort agents by capability relevance
      const sortedAgents = [...agents].sort((a, b) => {
        // IT Lead should always be first for routing decisions
        if (a.name.toLowerCase().includes('lead')) return -1;
        if (b.name.toLowerCase().includes('lead')) return 1;
        return 0;
      });
      setAvailableAgents(sortedAgents);
    }
  }, [agents]);

  const validateForm = () => {
    const newErrors = {};
    
    if (!taskData.title.trim()) {
      newErrors.title = 'Task title is required';
    } else if (taskData.title.length < 3) {
      newErrors.title = 'Title must be at least 3 characters';
    }
    
    if (!taskData.description.trim()) {
      newErrors.description = 'Description is required';
    } else if (taskData.description.length < 10) {
      newErrors.description = 'Description must be at least 10 characters';
    }

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleSubmit = async () => {
    if (!validateForm()) {
      return;
    }

    // Build complete task object with all metadata
    const fullTaskData = {
      ...taskData,
      task_id: `task-${Date.now()}`,
      submitted_at: new Date().toISOString(),
      context: {
        ...(taskData.context || {}),
        tags: taskData.tags,
        attachments: taskData.attachments.map(a => ({
          name: a.name || 'unnamed',
          type: a.type || 'text/plain'
        })),
        deploy_after_implementation: taskData.deployAfterImplementation,
        requires_client: taskData.requiresClient
      }
    };

    onSubmit(fullTaskData);
  };

  const handleChange = (field) => (e) => {
    setTaskData(prev => ({ ...prev, [field]: e.target.value }));
    if (errors[field]) {
      setErrors(prev => ({ ...prev, [field]: '' }));
    }
  };

  const handleSelectChange = (field) => (e) => {
    const value = typeof e.target.value === 'string' ? e.target.value : e.target.value.join(',');
    setTaskData(prev => ({ ...prev, [field]: e.target.value }));
  };

  const handleCheckboxChange = (value) => {
    setTaskData(prev => ({
      ...prev,
      tags: prev.tags.includes(value)
        ? prev.tags.filter(t => t !== value)
        : [...prev.tags, value]
    }));
  };

  const toggleAccordion = (section) => {
    setExpandedSections(prev => ({ ...prev, [section]: !prev[section] }));
  };

  // Available agent roles for assignment
  const availableAgentRoles = [
    { id: 'IT Lead', name: 'IT Lead', capabilities: ['assign_task', 'route_to_specialist', 'llm_planning'] },
    { id: 'Implementation Engineer', name: 'Implementation Engineer', capabilities: ['implement_feature', 'generate_code', 'refactor_code'] },
    { id: 'Requirements Engineer', name: 'Requirements Engineer', capabilities: ['analyze_requirements', 'validate_requirements', 'resolve_ambiguity'] },
    { id: 'Code Reviewer', name: 'Code Reviewer', capabilities: ['review_code', 'check_style_compliance'] },
    { id: 'QA Test Engineer', name: 'QA Test Engineer', capabilities: ['generate_test_suite', 'run_tests', 'quality_assurance'] },
    { id: 'Security Engineer', name: 'Security Engineer', capabilities: ['perform_security_analysis', 'vulnerability_scan'] },
    { id: 'DevOps Engineer', name: 'DevOps Engineer', capabilities: ['orchestrate_deployments', 'configure_infrastructure'] }
  ];

  // Priority options
  const priorityOptions = [
    { value: 'low', label: 'Low', color: 'default' },
    { value: 'medium', label: 'Medium', color: 'info' },
    { value: 'high', label: 'High', color: 'warning' },
    { value: 'critical', label: 'Critical', color: 'error' }
  ];

  return (
    <Dialog 
      open={open} 
      onClose={onClose}
      maxWidth="md"
      fullWidth
    >
      <DialogTitle>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <AddIcon color="primary" />
          <Typography variant="h6">Create New Task</Typography>
        </Box>
      </DialogTitle>

      <DialogContent>
        {/* Basic Information */}
        <Accordion 
          expanded={expandedSections.basic} 
          onChange={() => toggleAccordion('basic')}
          sx={{ mb: 2 }}
        >
          <AccordionSummary expandIcon={<ExpandMoreIcon />}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <SmartToyIcon fontSize="small" color="primary" />
              <Typography>Basic Information</Typography>
            </Box>
          </AccordionSummary>
          
          <AccordionDetails>
            <TextField
              fullWidth
              margin="dense"
              name="title"
              label="Task Title *"
              type="text"
              variant="outlined"
              value={taskData.title}
              onChange={handleChange('title')}
              error={!!errors.title}
              helperText={errors.title}
              placeholder="e.g., Implement user authentication feature"
            />

            <TextField
              fullWidth
              margin="dense"
              name="description"
              label="Description *"
              type="text"
              variant="outlined"
              multiline
              rows={4}
              value={taskData.description}
              onChange={handleChange('description')}
              error={!!errors.description}
              helperText={errors.description}
              placeholder="e.g., Implement JWT-based authentication with refresh tokens..."
            />

            <Box sx={{ display: 'flex', gap: 2, mt: 2 }}>
              <FormControl fullWidth>
                <InputLabel>Priority</InputLabel>
                <Select
                  name="priority"
                  value={taskData.priority}
                  label="Priority"
                  onChange={handleSelectChange('priority')}
                >
                  {priorityOptions.map(opt => (
                    <MenuItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>

              <TextField
                fullWidth
                margin="dense"
                name="dueDate"
                label="Due Date (Optional)"
                type="date"
                variant="outlined"
                value={taskData.dueDate}
                onChange={handleChange('dueDate')}
                InputLabelProps={{ shrink: true }}
              />
            </Box>
          </AccordionDetails>
        </Accordion>

        {/* Routing Configuration */}
        <Accordion 
          expanded={expandedSections.routing} 
          onChange={() => toggleAccordion('routing')}
          sx={{ mb: 2 }}
        >
          <AccordionSummary expandIcon={<ExpandMoreIcon />}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <RouteIcon fontSize="small" color="warning" />
              <Typography>Routing & Assignment</Typography>
            </Box>
          </AccordionSummary>
          
          <AccordionDetails>
            <FormControl fullWidth margin="dense">
              <InputLabel>Assign To (Initial)</InputLabel>
              <Select
                name="assignee"
                value={taskData.assignee}
                label="Assign To (Initial)"
                onChange={handleSelectChange('assignee')}
              >
                {availableAgentRoles.map(agent => (
                  <MenuItem key={agent.id} value={agent.id}>
                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                      <SmartToyIcon fontSize="small" />
                      <span>{agent.name}</span>
                    </Box>
                  </MenuItem>
                ))}
              </Select>
              <FormHelperText>
                IT Lead will intelligently route this task to the appropriate agent based on content analysis
              </FormHelperText>
            </FormControl>

            {/* Deployment Option */}
            <Box sx={{ 
              mt: 2, 
              p: 2, 
              border: '1px solid', 
              borderColor: taskData.deployAfterImplementation ? 'success.main' : 'divider',
              borderRadius: 1,
              bgcolor: taskData.deployAfterImplementation ? 'success.50' : 'transparent'
            }}>
              <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5 }}>
                <Checkbox
                  checked={taskData.deployAfterImplementation}
                  onChange={(e) => setTaskData(prev => ({
                    ...prev,
                    deployAfterImplementation: e.target.checked
                  }))}
                  color="success"
                  size="medium"
                />
                <Box sx={{ flex: 1 }}>
                  <Typography variant="subtitle2" fontWeight="bold" color={taskData.deployAfterImplementation ? 'success.main' : 'text.primary'}>
                    Deploy after implementation
                  </Typography>
                  <Typography variant="caption" color="textSecondary">
                    When enabled, the application will be automatically deployed to a Docker container after implementation is complete. 
                    You will receive a public URL to access the deployed application.
                  </Typography>
                  {taskData.deployAfterImplementation && (
                    <Box sx={{ mt: 1, display: 'flex', alignItems: 'center', gap: 1 }}>
                      <RouteIcon fontSize="small" color="success" />
                      <Typography variant="caption" color="success.main" fontWeight="bold">
                        Workflow: Requirements → Implementation → DevOps Deployment
                      </Typography>
                    </Box>
                  )}
                </Box>
              </Box>
            </Box>

            {/* Client Verification Option */}
            <Box sx={{
              mt: 2,
              p: 2,
              border: '1px solid',
              borderColor: taskData.requiresClient ? 'info.main' : 'divider',
              borderRadius: 1,
              bgcolor: taskData.requiresClient ? 'info.50' : 'transparent'
            }}>
              <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5 }}>
                <Checkbox
                  checked={taskData.requiresClient}
                  onChange={(e) => setTaskData(prev => ({
                    ...prev,
                    requiresClient: e.target.checked
                  }))}
                  color="info"
                  size="medium"
                />
                <Box sx={{ flex: 1 }}>
                  <Typography variant="subtitle2" fontWeight="bold" color={taskData.requiresClient ? 'info.main' : 'text.primary'}>
                    Requires client
                  </Typography>
                  <Typography variant="caption" color="textSecondary">
                    The team also generates client.py — a standalone verification client that
                    exercises the service end-to-end (run as: python client.py &lt;BASE_URL&gt;).
                    It is executed against the deployed URL as an acceptance test.
                  </Typography>
                </Box>
              </Box>
            </Box>

            {/* Tags for categorization */}
            <Box sx={{ mt: 2 }}>
              <Typography variant="subtitle2" gutterBottom>Tags (Optional)</Typography>
              <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mb: 1 }}>
                {['bug', 'feature', 'refactor', 'documentation', 'security', 'performance'].map(tag => (
                  <Checkbox
                    key={tag}
                    checked={taskData.tags.includes(tag)}
                    onChange={() => handleCheckboxChange(tag)}
                    label={tag.charAt(0).toUpperCase() + tag.slice(1)}
                    size="small"
                  />
                ))}
              </Box>
            </Box>

            {/* Dependencies */}
            <TextField
              fullWidth
              margin="dense"
              name="dependencies"
              label="Dependencies (Optional)"
              type="text"
              variant="outlined"
              multiline
              rows={2}
              value={taskData.dependencies.join(', ')}
              onChange={(e) => setTaskData(prev => ({
                ...prev,
                dependencies: e.target.value.split(',').map(d => d.trim()).filter(Boolean)
              }))}
              placeholder="e.g., task-123, feature-auth"
            />
          </AccordionDetails>
        </Accordion>

        {/* Additional Context */}
        <Accordion 
          expanded={expandedSections.metadata} 
          onChange={() => toggleAccordion('metadata')}
          sx={{ mb: 2 }}
        >
          <AccordionSummary expandIcon={<ExpandMoreIcon />}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <DocumentIcon fontSize="small" color="action" />
              <Typography>Additional Context & Metadata</Typography>
            </Box>
          </AccordionSummary>
          
          <AccordionDetails>
            {/* Code Diff / Attachments */}
            <TextField
              fullWidth
              margin="dense"
              name="codeDiff"
              label="Code Diff / Technical Details (Optional)"
              type="text"
              variant="outlined"
              multiline
              rows={3}
              value={taskData.context?.code_diff || ''}
              onChange={(e) => setTaskData(prev => ({
                ...prev,
                context: { ...prev.context, code_diff: e.target.value }
              }))}
              placeholder="Paste code diff or technical specifications here..."
            />

            {/* Programming Language */}
            <Box sx={{ display: 'flex', gap: 2 }}>
              <TextField
                fullWidth
                margin="dense"
                name="language"
                label="Programming Language (Optional)"
                type="text"
                variant="outlined"
                value={taskData.context?.programming_language || ''}
                onChange={(e) => setTaskData(prev => ({
                  ...prev,
                  context: { ...prev.context, programming_language: e.target.value }
                }))}
              />
              
              <TextField
                fullWidth
                margin="dense"
                name="framework"
                label="Framework / Library (Optional)"
                type="text"
                variant="outlined"
                value={taskData.context?.framework || ''}
                onChange={(e) => setTaskData(prev => ({
                  ...prev,
                  context: { ...prev.context, framework: e.target.value }
                }))}
              />
            </Box>

            {/* Product iteration: build on top of a product mirror */}
            <FormControl fullWidth margin="dense" size="small">
              <InputLabel>Продукт (итерация поверх зеркала, опционально)</InputLabel>
              <Select
                value={taskData.context?.product_id || ''}
                label="Продукт (итерация поверх зеркала, опционально)"
                onChange={(e) => setTaskData(prev => ({
                  ...prev,
                  context: { ...prev.context, product_id: e.target.value || undefined }
                }))}
              >
                <MenuItem value="">— с нуля (без продукта) —</MenuItem>
                {products.map(p => (
                  <MenuItem key={p.id} value={p.id}>{p.name}</MenuItem>
                ))}
              </Select>
              <FormHelperText>
                Если выбран — кодер клонирует зеркало продукта и работает поверх него
              </FormHelperText>
            </FormControl>

            {/* Spec-first (OpenSpec): change proposal + human approval before code */}
            <FormControlLabel
              sx={{ mt: 1 }}
              control={
                <Checkbox
                  checked={!!taskData.context?.spec_first}
                  onChange={(e) => setTaskData(prev => ({
                    ...prev,
                    context: { ...prev.context, spec_first: e.target.checked }
                  }))}
                />
              }
              label="Спека перед кодом (для продуктовых задач включено по умолчанию; снимите галку, чтобы выключить)"
            />

            {/* Imagery policy: who decides about AI-generated UI art */}
            <FormControl fullWidth margin="dense" size="small">
              <InputLabel>Картинки для UI</InputLabel>
              <Select
                value={taskData.context?.visual_assets || ''}
                label="Картинки для UI"
                onChange={(e) => setTaskData(prev => ({
                  ...prev,
                  context: { ...prev.context, visual_assets: e.target.value || undefined }
                }))}
              >
                <MenuItem value="">— решает кодер (обоснует в README)</MenuItem>
                <MenuItem value="generate">разрешить генерировать (flux2)</MenuItem>
                <MenuItem value="forbid">не генерировать (только CSS/SVG/свои файлы)</MenuItem>
              </Select>
              <FormHelperText>
                Решение передаётся кодеру явно; в README артефакта обязателен раздел
                «Visual assets» — список сгенерированного (prompt+seed) или причина отказа
              </FormHelperText>
            </FormControl>

            {/* Artifact kind: binary deliverables (APK/CLI/image) skip the web
                gates; empty = resolve from the description keywords */}
            <Box sx={{ display: 'flex', gap: 2 }}>
              <FormControl fullWidth margin="dense" size="small">
                <InputLabel>Тип артефакта</InputLabel>
                <Select
                  value={taskData.context?.artifact_kind || ''}
                  label="Тип артефакта"
                  onChange={(e) => setTaskData(prev => ({
                    ...prev,
                    context: {
                      ...prev.context,
                      artifact_kind: e.target.value || undefined,
                      artifact_subtype: e.target.value === 'binary'
                        ? prev.context?.artifact_subtype : undefined
                    }
                  }))}
                >
                  <MenuItem value="">— определить по описанию (по умолчанию веб-сервис)</MenuItem>
                  <MenuItem value="web-service">веб-сервис (deploy + visual review)</MenuItem>
                  <MenuItem value="binary">бинарный файл (APK / CLI / образ)</MenuItem>
                </Select>
              </FormControl>
              {taskData.context?.artifact_kind === 'binary' && (
                <FormControl fullWidth margin="dense" size="small">
                  <InputLabel>Подтип</InputLabel>
                  <Select
                    value={taskData.context?.artifact_subtype || ''}
                    label="Подтип"
                    onChange={(e) => setTaskData(prev => ({
                      ...prev,
                      context: { ...prev.context, artifact_subtype: e.target.value || undefined }
                    }))}
                  >
                    <MenuItem value="">— определить по дереву сборки</MenuItem>
                    <MenuItem value="android-apk">android-apk</MenuItem>
                    <MenuItem value="cli">cli</MenuItem>
                    <MenuItem value="container-only">container-only</MenuItem>
                  </Select>
                </FormControl>
              )}
            </Box>
            {taskData.context?.artifact_kind === 'binary' && (
              <FormHelperText>
                Стадии deploy / healthcheck / visual_review для такого типа не
                вызываются; собранный файл публикуется ссылкой со sha256 и размером
              </FormHelperText>
            )}

            {/* Native attachments: photos shipped with the task (input/ in the coder workspace) */}
            <Box sx={{ mt: 1 }}>
              <Button
                size="small"
                variant="outlined"
                component="label"
                startIcon={<AttachFileIcon />}
              >
                Приложить фотографии
                <input
                  hidden
                  type="file"
                  accept="image/*"
                  multiple
                  onChange={(e) => setTaskData(prev => ({
                    ...prev,
                    attachments: Array.from(e.target.files || [])
                  }))}
                />
              </Button>
              {(taskData.attachments || []).length > 0 && (
                <Typography variant="caption" display="block" color="text.secondary">
                  {(taskData.attachments || []).map(f => `${f.name} (${Math.round(f.size / 1024)} КБ)`).join(', ')}
                  {' '}— кодер получит их в папке input/ проекта
                </Typography>
              )}
            </Box>

            {/* Prerequisites: this task waits for those tasks to be done */}
            <TextField
              fullWidth
              margin="dense"
              size="small"
              label="Зависит от задач (id через запятую)"
              placeholder="task-1796049405138, task-..."
              value={(taskData.context?.depends_on || []).join(', ')}
              onChange={(e) => setTaskData(prev => ({
                ...prev,
                context: {
                  ...prev.context,
                  depends_on: e.target.value.split(',').map(s => s.trim()).filter(Boolean)
                }
              }))}
              helperText="Не начнётся, пока указанные задачи не станут done. Отменённая (cancelled) зависимость считается снятой."
            />

            {/* Acceptance Criteria */}
            <TextField
              fullWidth
              margin="dense"
              name="acceptanceCriteria"
              label="Acceptance Criteria (Optional)"
              type="text"
              variant="outlined"
              multiline
              rows={3}
              value={taskData.context?.acceptance_criteria || ''}
              onChange={(e) => setTaskData(prev => ({
                ...prev,
                context: { ...prev.context, acceptance_criteria: e.target.value }
              }))}
              placeholder="Each criterion on a new line..."
            />

            {/* Business Context */}
            <TextField
              fullWidth
              margin="dense"
              name="businessContext"
              label="Business Context (Optional)"
              type="text"
              variant="outlined"
              multiline
              rows={2}
              value={taskData.context?.business_context || ''}
              onChange={(e) => setTaskData(prev => ({
                ...prev,
                context: { ...prev.context, business_context: e.target.value }
              }))}
            />
          </AccordionDetails>
        </Accordion>

        {/* Agent Status Summary */}
        <Box sx={{ mt: 3 }}>
          <Divider sx={{ mb: 2 }} />
          <Typography variant="subtitle2" color="textSecondary">
            Available Agents ({availableAgents.length})
          </Typography>
          <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mt: 1 }}>
            {availableAgentRoles.map(agent => (
              <Card 
                key={agent.id} 
                variant="outlined" 
                sx={{ 
                  minWidth: 150,
                  opacity: taskData.assignee === agent.id ? 1 : 0.7
                }}
              >
                <CardContent>
                  <Typography variant="body2" fontWeight="bold">{agent.name}</Typography>
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, mt: 0.5 }}>
                    <SmartToyIcon fontSize="small" />
                    <Typography variant="caption">
                      {agent.capabilities.length} capabilities
                    </Typography>
                  </Box>
                </CardContent>
              </Card>
            ))}
          </Box>
        </Box>
      </DialogContent>

      <DialogActions sx={{ p: 3 }}>
        <Button onClick={onClose}>Cancel</Button>
        <Button 
          onClick={handleSubmit}
          variant="contained"
          startIcon={<AddIcon />}
          disabled={!taskData.title || !taskData.description}
        >
          Submit Task
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default AddTaskForm;
