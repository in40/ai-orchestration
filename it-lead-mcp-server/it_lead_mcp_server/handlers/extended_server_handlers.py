"""
Extended IT Lead Server Handlers for MCP Server
Implements enhanced IT lead specific functionality for software development teams
Preserves all existing functionality while adding new capabilities
"""
import time
import json
import os
import threading
from typing import Dict, Any, List, Optional
from ..utils.json_rpc import JsonRpcHandler, JsonRpcMessage
import requests
from concurrent.futures import ThreadPoolExecutor

# Import the new handler modules
from .strategic_planning_handlers import StrategicPlanningHandlers
from .advanced_assignment_handlers import AdvancedAssignmentHandlers
from .quality_gate_handlers import QualityGateHandlers
from .human_interface_handlers import HumanInterfaceHandlers
from .advanced_orchestration_handlers import AdvancedOrchestrationHandlers
from .async_task_handlers import AsyncTaskHandlers
from ..utils.titles import human_title


class ExtendedItLeadServerHandlers:
    """Handles extended IT lead specific MCP server methods for software development teams"""

    def __init__(self, enable_registry: bool = True, use_postgres: bool = True,
                 postgres_config: Optional[Dict[str, Any]] = None, client_handlers=None,
                 llm_provider_url: str = None,  # REQUIRED from config
                 llm_model: str = None,  # REQUIRED from config
                 prompts_dir: str = "."):
        # Initialize the original IT Lead tools for backward compatibility
        self.tools: List[Dict[str, Any]] = [
            {
                "name": "assign_task",
                "description": "Assign a development task to a team member or sub-agent",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Unique identifier for the task"},
                        "task_description": {"type": "string", "description": "Detailed description of the task"},
                        "assignee": {"type": "string", "description": "Team member or agent to assign the task to"},
                        "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"], "default": "medium"},
                        "deadline": {"type": "string", "description": "Deadline for the task in ISO format"}
                    },
                    "required": ["task_id", "task_description", "assignee"]
                }
            },
            {
                "name": "deploy_product",
                "description": "Create (idempotently) a deploy task for a "
                               "product that has code but no container: "
                               "validates the repo and the runtime, reuses an "
                               "unfinished deploy task if one exists, "
                               "otherwise assigns through the same mechanism "
                               "as the task board. Returns {task_id, "
                               "status: 'queued'}.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer",
                                                      "description": "products.id"}},
                                "required": ["id"]}
            },
            {
                "name": "review_code",
                "description": "Review code submitted by team members",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pull_request_id": {"type": "string", "description": "ID of the pull request to review"},
                        "code_diff": {"type": "string", "description": "Code changes to review"},
                        "reviewer": {"type": "string", "description": "Team member assigned to review"}
                    },
                    "required": ["pull_request_id", "code_diff"]
                }
            },
            {
                "name": "generate_project_plan",
                "description": "Generate a project plan based on requirements",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "requirements": {"type": "string", "description": "Project requirements"},
                        "team_size": {"type": "integer", "description": "Number of team members", "default": 3},
                        "timeline_weeks": {"type": "integer", "description": "Timeline in weeks", "default": 8}
                    },
                    "required": ["requirements"]
                }
            },
            {
                "name": "analyze_architecture",
                "description": "Analyze software architecture and suggest improvements",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "current_architecture": {"type": "string", "description": "Current architecture description"},
                        "requirements": {"type": "string", "description": "System requirements"},
                        "constraints": {"type": "string", "description": "Technical or business constraints"}
                    },
                    "required": ["current_architecture", "requirements"]
                }
            },
            {
                "name": "schedule_team_meeting",
                "description": "Schedule a team meeting to discuss project matters",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "meeting_type": {"type": "string", "enum": ["standup", "planning", "retrospective", "ad_hoc"], "default": "standup"},
                        "attendees": {"type": "array", "items": {"type": "string"}, "description": "List of attendees"},
                        "agenda": {"type": "string", "description": "Meeting agenda"},
                        "datetime": {"type": "string", "description": "Meeting date and time in ISO format"}
                    },
                    "required": ["meeting_type", "attendees", "datetime"]
                }
            },
            {
                "name": "track_task_progress",
                "description": "Track progress of assigned tasks",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_ids": {"type": "array", "items": {"type": "string"}, "description": "List of task IDs to track"},
                        "include_details": {"type": "boolean", "default": False, "description": "Include detailed progress information"}
                    },
                    "required": ["task_ids"]
                }
            },
            {
                "name": "get_all_tasks",
                "description": "Retrieve all tasks from the system",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status_filter": {"type": "string", "description": "Filter tasks by status (optional)"},
                        "limit": {"type": "integer", "description": "Limit number of returned tasks (optional)"}
                    }
                }
            },
            {
                "name": "list_deployments",
                "description": "List all deployed applications (proxies to DevOps Engineer agent via MCP)",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status_filter": {"type": "string", "enum": ["running", "stopped", "all"], "default": "running", "description": "Filter deployments by status"}
                    }
                }
            },
            {
                "name": "stop_deployment",
                "description": "Stop a running deployment (proxies to DevOps Engineer agent)",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task ID of deployment to stop"}
                    },
                    "required": ["task_id"]
                }
            },
            {
                "name": "start_deployment",
                "description": "Start a stopped deployment (proxies to DevOps Engineer agent)",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "container_id": {"type": "string", "description": "Container ID to start"}
                    },
                    "required": ["container_id"]
                }
            },
            {
                "name": "delete_deployment",
                "description": "Delete a deployment permanently (proxies to DevOps Engineer agent)",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "container_id": {"type": "string", "description": "Container ID to delete"}
                    },
                    "required": ["container_id"]
                }
            },
            {
                "name": "get_task_history",
                "description": "Get the complete status history of a specific task with timestamps",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the task to get history for"}
                    },
                    "required": ["task_id"]
                }
            },
            {
                "name": "resolve_permission",
                "description": "Reply to a pending opencode permission ask that is blocking a "
                               "task's agent session (approve once/always or reject).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "decision": {"type": "string", "enum": ["once", "always", "reject"],
                                     "description": "How to answer the pending ask"}
                    },
                    "required": ["task_id", "decision"]
                }
            },
            {
                "name": "delete_task",
                "description": "Delete a specific task from the system",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the task to delete"}
                    },
                    "required": ["task_id"]
                }
            },
            {
                "name": "check_agent_task_status",
                "description": "Check real-time task status directly with the assigned agent via MCP",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the task to check"},
                        "assigned_agent": {"type": "string", "description": "Name of the assigned agent (e.g., 'implementation-engineer')"}
                    },
                    "required": ["task_id"]
                }
            }
        ]

        # Initialize async_task_handlers early (before _add_enhanced_tools is called)
        # This prevents AttributeError when _add_enhanced_tools() tries to access self.async_task_handlers
        self.async_task_handlers = None

        # Add enhanced tools from new modules
        self._add_enhanced_tools()

        self.resources: List[Dict[str, Any]] = [
            {
                "uri": "it-lead://resource/team-status",
                "name": "Team Status Report",
                "description": "Current status of the development team"
            },
            {
                "uri": "it-lead://resource/project-plan",
                "name": "Project Plan",
                "description": "Current project plan and milestones"
            },
            {
                "uri": "it-lead://resource/architecture-document",
                "name": "Architecture Document",
                "description": "Software architecture documentation"
            }
        ]

        # Add enhanced resources from new modules
        self._add_enhanced_resources()

        self.prompts: List[Dict[str, Any]] = [
            {
                "name": "task_assignment_prompt",
                "description": "Prompt for assigning tasks to team members",
                "arguments": [
                    {
                        "name": "task_description",
                        "type": "string",
                        "description": "Description of the task to assign"
                    },
                    {
                        "name": "assignee",
                        "type": "string",
                        "description": "Team member or agent to assign the task to"
                    },
                    {
                        "name": "deadline",
                        "type": "string",
                        "description": "Deadline for the task"
                    }
                ]
            },
            {
                "name": "code_review_prompt",
                "description": "Prompt for conducting code reviews",
                "arguments": [
                    {
                        "name": "code_diff",
                        "type": "string",
                        "description": "Code changes to review"
                    },
                    {
                        "name": "review_guidelines",
                        "type": "string",
                        "description": "Guidelines for the code review"
                    }
                ]
            },
            {
                "name": "architecture_advice_prompt",
                "description": "Prompt for providing architecture advice",
                "arguments": [
                    {
                        "name": "current_architecture",
                        "type": "string",
                        "description": "Current architecture description"
                    },
                    {
                        "name": "requirements",
                        "type": "string",
                        "description": "System requirements"
                    }
                ]
            }
        ]

        # Optional registry functionality
        self.enable_registry = enable_registry
        self.service_registry = None
        self.postgres_config = postgres_config or {}

        # Client handlers for server-initiated requests
        self.client_handlers = client_handlers

        # LLM Configuration
        self.llm_provider_url = llm_provider_url
        self.llm_model = llm_model
        self.prompts_dir = prompts_dir

        # Initialize task storage - PostgreSQL only, fail if unavailable
        try:
            from ..utils.task_storage import TaskStorage
            if not use_postgres or not self.postgres_config:
                raise ValueError("PostgreSQL is required for task storage. Configure with --use-postgres and --postgres-* options")
            self.task_storage = TaskStorage(
                host=self.postgres_config.get("host", "localhost"),
                port=self.postgres_config.get("port", 5432),
                database=self.postgres_config.get("database", "mcp_registry"),
                user=self.postgres_config.get("user", "postgres"),
                password=self.postgres_config.get("password", "")
            )
            print("✅ Task storage initialized with PostgreSQL")
        except Exception as e:
            print(f"❌ Failed to initialize task storage (PostgreSQL required): {e}")
            raise

        if self.enable_registry:
            # Use PostgreSQL for service registry
            self._initialize_registry()

        # Add registry-specific tools if enabled
        if self.enable_registry:
            self._add_registry_methods()

        # Initialize LLM client
        from ..utils.llm_client import MockLlmClient
        self.llm_client = MockLlmClient(self.llm_provider_url, self.llm_model)

        # Initialize task assignment manager (for intelligent routing and forwarding)
        try:
            from ..utils.task_assignment import TaskAssignmentManager
            # Use MCP Registry Client to discover agents via MCP protocol (port 3031)
            # This is the CORRECT architecture - IT Lead communicates with Registry Server via MCP,
            # NOT direct database access. The Registry Server (port 3031) manages the PostgreSQL DB.
            self.task_assignment_manager = TaskAssignmentManager(
                llm_client=self.llm_client,
                service_registry=self.service_registry,  # Deprecated, kept for backward compatibility
                task_storage=self.task_storage,
                mcp_registry_endpoint="http://127.0.0.1:3031/mcp"  # MCP Registry Server endpoint
            )
            print("✅ Task assignment manager initialized successfully with MCP Registry Client")
        except Exception as e:
            print(f"❌ Failed to initialize task assignment manager: {e}")
            import traceback
            traceback.print_exc()
            self.task_assignment_manager = None
        
        # Initialize agent status checker (for tracking task status with agents)
        try:
            from ..utils.agent_status_checker import AgentStatusChecker
            self.agent_status_checker = AgentStatusChecker(
                service_registry=self.service_registry,
                task_storage=self.task_storage
            )
            print("✅ Agent status checker initialized successfully")
        except Exception as e:
            print(f"❌ Failed to initialize agent status checker: {e}")
            self.agent_status_checker = None

        # Initialize enhanced agent registry
        from ..utils.enhanced_agent_registry import EnhancedAgentRegistry
        self.enhanced_agent_registry = EnhancedAgentRegistry(self.service_registry)

        # Initialize enhanced handler modules
        self.strategic_planning_handlers = StrategicPlanningHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage
        )
        
        self.advanced_assignment_handlers = AdvancedAssignmentHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage
        )
        
        self.quality_gate_handlers = QualityGateHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage,
            task_assignment_manager=self.task_assignment_manager
        )
        
        self.human_interface_handlers = HumanInterfaceHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage,
            task_assignment_manager=self.task_assignment_manager
        )
        
        self.advanced_orchestration_handlers = AdvancedOrchestrationHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage
        )

        # Initialize async task handlers
        from ..client import McpClient
        self.async_task_handlers = AsyncTaskHandlers(
            llm_client=self.llm_client,
            agent_registry=self.enhanced_agent_registry,
            task_storage=self.task_storage,
            mcp_client_factory=lambda endpoint: McpClient(endpoint=endpoint),
            notification_manager=None  # Will be set up if needed
        )

    def _add_enhanced_tools(self):
        """Add enhanced tools from new modules"""
        # Add strategic planning tools
        strategic_planning_tools = [
            {
                "name": "decompose_requirements",
                "description": "Decompose high-level requirements into actionable tasks",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "requirement_document": {"type": "string", "description": "High-level requirement document"},
                        "project_context": {"type": "string", "description": "Project context and constraints"},
                        "existing_artifacts": {"type": "array", "items": {"type": "string"}, "description": "Existing project artifacts"}
                    },
                    "required": ["requirement_document", "project_context"]
                }
            },
            {
                "name": "sequence_sdlc_tasks",
                "description": "Organize tasks into SDLC phases with proper dependencies",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tasks": {
                            "type": "array", 
                            "items": {"$ref": "#/definitions/task"},
                            "description": "List of tasks to sequence"
                        },
                        "project_constraints": {"type": "object", "description": "Project timeline and resource constraints"},
                        "phase_requirements": {"type": "object", "description": "Phase-specific requirements"}
                    },
                    "required": ["tasks"]
                }
            },
            {
                "name": "manage_dependencies",
                "description": "Manage and track dependencies between tasks",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tasks": {"type": "array", "items": {"$ref": "#/definitions/task"}},
                        "dependency_rules": {"type": "object", "description": "Rules for dependency management"}
                    },
                    "required": ["tasks"]
                }
            },
            {
                "name": "balance_agent_load",
                "description": "Balance workload across available agents",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task": {"$ref": "#/definitions/task"},
                        "agent_pool": {"type": "array", "items": {"type": "string"}, "description": "Pool of available agents"},
                        "load_balancing_strategy": {"type": "string", "enum": ["round_robin", "least_loaded", "capability_optimized"]}
                    },
                    "required": ["task", "agent_pool"]
                }
            },
            {
                "name": "match_agent_to_task",
                "description": "Match the most suitable agent to a specific task",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task": {"$ref": "#/definitions/task"},
                        "candidate_agents": {"type": "array", "items": {"type": "string"}, "description": "Candidate agent IDs"},
                        "matching_strategy": {"type": "string", "enum": ["semantic", "llm_evaluated", "hybrid"]}
                    },
                    "required": ["task", "candidate_agents"]
                }
            },
            {
                "name": "check_agent_availability",
                "description": "Check real-time availability of an agent",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string", "description": "ID of the agent to check"},
                        "task_requirements": {"type": "object", "description": "Requirements for the task"}
                    },
                    "required": ["agent_id"]
                }
            },
            {
                "name": "validate_output_against_criteria",
                "description": "Validate agent output against acceptance criteria",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the task"},
                        "output": {"type": "string", "description": "Output to validate"},
                        "acceptance_criteria": {"type": "string", "description": "Acceptance criteria to validate against"},
                        "quality_standards": {"type": "object", "description": "Quality standards to apply"}
                    },
                    "required": ["task_id", "output", "acceptance_criteria"]
                }
            },
            {
                "name": "escalate_to_human",
                "description": "Escalate decision to human operator",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the task requiring escalation"},
                        "reason": {"type": "string", "description": "Reason for escalation"},
                        "context": {"type": "object", "description": "Context for the decision"},
                        "options": {"type": "array", "items": {"type": "string"}, "description": "Available options for decision"}
                    },
                    "required": ["task_id", "reason", "context"]
                }
            },
            {
                "name": "execute_workflow",
                "description": "Execute a defined workflow pattern",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workflow_type": {"type": "string", "enum": ["sequential", "parallel", "iterative", "event_driven"]},
                        "tasks": {"type": "array", "items": {"$ref": "#/definitions/task"}},
                        "context": {"type": "object", "description": "Workflow execution context"}
                    },
                    "required": ["workflow_type", "tasks"]
                }
            },
            {
                "name": "process_event",
                "description": "Process an event and trigger appropriate responses",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "event_type": {"type": "string", "description": "Type of event"},
                        "event_data": {"type": "object", "description": "Event-specific data"},
                        "handlers": {"type": "array", "items": {"type": "string"}, "description": "Event handlers to trigger"}
                    },
                    "required": ["event_type", "event_data"]
                }
            },
            {
                "name": "resolve_conflict",
                "description": "Resolve conflicts between agent outputs",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "outputs": {"type": "array", "items": {"type": "object"}, "description": "Conflicting outputs"},
                        "context": {"type": "object", "description": "Context of the conflict"},
                        "resolution_strategy": {"type": "string", "enum": ["majority", "expert", "compromise", "llm_mediated"]}
                    },
                    "required": ["outputs", "context"]
                }
            }
        ]

        # Add all enhanced tools to the main tools list
        self.tools.extend(strategic_planning_tools)

        # Add async task tools
        if self.async_task_handlers:
            async_task_tools = self.async_task_handlers.tools
        else:
            async_task_tools = []
        
        self.tools.extend(async_task_tools)

    def _add_enhanced_resources(self):
        """Add enhanced resources from new modules"""
        enhanced_resources = [
            {
                "uri": "it-lead://resource/strategic-plan",
                "name": "Strategic Plan",
                "description": "Decomposed strategic plan with tasks and dependencies"
            },
            {
                "uri": "it-lead://resource/quality-dashboard",
                "name": "Quality Dashboard",
                "description": "Real-time quality metrics dashboard"
            },
            {
                "uri": "it-lead://resource/progress-report",
                "name": "Progress Report",
                "description": "Comprehensive project progress report"
            }
        ]
        
        # Add all enhanced resources to the main resources list
        self.resources.extend(enhanced_resources)

    def _initialize_registry(self):
        """Initialize the service registry with PostgreSQL"""
        try:
            if self.postgres_config:
                from ..utils.postgres_registry_db import PostgresServiceRegistry
                self.service_registry = PostgresServiceRegistry(
                    host=self.postgres_config.get("host", "localhost"),
                    port=self.postgres_config.get("port", 5432),
                    database=self.postgres_config.get("database", "mcp_registry"),
                    user=self.postgres_config.get("user", "postgres"),
                    password=self.postgres_config.get("password", "")
                )
                print("✅ PostgreSQL registry initialized")
        except Exception as e:
            print(f"⚠️  Failed to initialize local registry: {e}")
            print("⚠️  Registry functionality will be disabled (will use MCP Registry Client instead)")
            self.enable_registry = False
            self.service_registry = None

    def _add_registry_methods(self):
        """Add registry-specific methods to the server"""
        # Only add registry tools if the registry is actually available and initialized
        if self.service_registry is not None:
            # Add registry tools to the tools list
            registry_tools = [
                {
                    "name": "registry/register",
                    "description": "Register a service with the MCP registry",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "Unique identifier for the service"},
                            "name": {"type": "string", "description": "Name of the service"},
                            "description": {"type": "string", "description": "Description of the service"},
                            "endpoint": {"type": "string", "description": "Endpoint URL for the service"},
                            "capabilities": {
                                "type": "object",
                                "description": "Capabilities of the service",
                                "properties": {
                                    "tools": {"type": "array", "items": {"type": "string"}},
                                    "resources": {"type": "array", "items": {"type": "string"}},
                                    "prompts": {"type": "array", "items": {"type": "string"}}
                                }
                            }
                        },
                        "required": ["id", "name", "description", "endpoint", "capabilities"]
                    }
                },
                {
                    "name": "registry/list",
                    "description": "List all registered services in the MCP registry",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "filter": {"type": "string", "description": "Optional filter for services"}
                        }
                    }
                },
                {
                    "name": "registry/unregister",
                    "description": "Unregister a service from the MCP registry",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "ID of the service to unregister"}
                        },
                        "required": ["id"]
                    }
                }
            ]

            # Add registry tools to the tools list
            self.tools.extend(registry_tools)

    def register_handlers(self, rpc_handler: JsonRpcHandler):
        """Register all server handlers with the RPC handler"""
        print("DEBUG: Registering handlers - tools/call mapped to self.handle_tools_call")
        # Standard MCP methods
        rpc_handler.register_request_handler('initialize', self.handle_initialize)
        rpc_handler.register_request_handler('tools/list', self.handle_tools_list)
        rpc_handler.register_request_handler('tools/call', self.handle_tools_call)
        rpc_handler.register_request_handler('resources/list', self.handle_resources_list)
        rpc_handler.register_request_handler('resources/read', self.handle_resources_read)
        rpc_handler.register_request_handler('prompts/list', self.handle_prompts_list)
        rpc_handler.register_request_handler('prompts/get', self.handle_prompts_get)
        rpc_handler.register_request_handler('shutdown', self.handle_shutdown)
        rpc_handler.register_request_handler('ping', self.handle_ping)

        # Registry handlers - available when registry is enabled and properly initialized
        if self.enable_registry and self.service_registry is not None:
            rpc_handler.register_request_handler('registry/register', self.handle_register_service)
            rpc_handler.register_request_handler('registry/list', self.handle_list_services)
            rpc_handler.register_request_handler('registry/unregister', self.handle_unregister_service)

        # Register the initialized request handler (acknowledges receipt of initialization)
        rpc_handler.register_request_handler('initialized', self.handle_initialized_request)

        # Register enhanced module handlers
        self.strategic_planning_handlers.register_handlers(rpc_handler)
        self.advanced_assignment_handlers.register_handlers(rpc_handler)
        self.quality_gate_handlers.register_handlers(rpc_handler)
        self.human_interface_handlers.register_handlers(rpc_handler)
        self.advanced_orchestration_handlers.register_handlers(rpc_handler)

    def handle_initialize(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle initialize request"""
        client_info = params.get("clientInfo", {})
        print(f"Initializing IT Lead connection with client: {client_info.get('name', 'Unknown')} v{client_info.get('version', 'Unknown')}")

        return {
            "protocolVersion": "2024-11-05",
            "serverInfo": {
                "name": "it-lead-mcp-server",
                "version": "1.0.0"
            },
            "capabilities": {
                "tools": {
                    "listChanged": True
                },
                "resources": {
                    "listChanged": True
                },
                "prompts": {
                    "listChanged": True
                }
            }
        }

    def handle_initialized_request(self, params: Dict[str, Any], request_id: str):
        """Handle initialized request - acknowledges receipt of server's initialization response"""
        print("Client acknowledged IT Lead server initialization response")
        # This is part of the handshake protocol, return an empty result
        return {}

    def handle_tools_list(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle tools/list request"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        # Extract pagination parameters if provided
        pagination = params.get("pagination", {})
        cursor = pagination.get("cursor")
        limit = min(pagination.get("limit", len(self.tools)), 100)  # Cap at 100

        # Apply pagination
        if cursor:
            # In a real implementation, cursor would be used to resume listing
            # For simplicity, we'll return all tools
            pass

        # Return tools with pagination info
        return {
            "tools": self.tools[:limit],
            "pagination": {
                "hasMore": len(self.tools) > limit,
                "nextCursor": f"cursor_{limit}" if len(self.tools) > limit else None
            } if limit < len(self.tools) else {}
        }

    def handle_tools_call(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle tools/call request - enhanced to support new modules"""
        try:
            print(f"DEBUG: handle_tools_call called with params: {params}")
            # Handle case where params is None (when no params are provided in the request)
            if params is None:
                params = {}

            # Support both "name" and "tool" as the parameter name for compatibility
            tool_name = params.get("name") or params.get("tool")
            tool_arguments = params.get("arguments", {})
            print(f"DEBUG: Processing tool: {tool_name}")

            # First, try enhanced modules - they may have tools not in main tools list
            # Strategic Planning
            try:
                result = self.strategic_planning_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Strategic planning result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning strategic planning result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in strategic_planning_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()

            # Advanced Assignment
            try:
                result = self.advanced_assignment_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Advanced assignment result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning advanced assignment result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in advanced_assignment_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()

            # Quality Gate
            try:
                result = self.quality_gate_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Quality gate result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning quality gate result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in quality_gate_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()

            # Human Interface
            try:
                result = self.human_interface_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Human interface result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning human interface result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in human_interface_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()
                # unknown tools return None; a raised exception here is a REAL
                # failure (e.g. products mirror not configured). Return it to
                # the caller instead of falling through to "tool not found",
                # which the web-ui rendered as a silent no-op.
                return {"success": False, "error": f"{type(e).__name__}: {e}"}

            # Advanced Orchestration
            try:
                result = self.advanced_orchestration_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Advanced orchestration result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning advanced orchestration result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in advanced_orchestration_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()

            # Async Task Handlers
            try:
                result = self.async_task_handlers.handle_tools_call(params, request_id)
                print(f"DEBUG: Async task result for tool {tool_name}: {result}")
                if result is not None:
                    print(f"DEBUG: Returning async task result for tool {tool_name}")
                    return result
            except Exception as e:
                print(f"ERROR in async_task_handlers.handle_tools_call: {e}")
                import traceback
                traceback.print_exc()

            print(f"DEBUG: No enhanced module handled the tool {tool_name}")

            # Find the tool in main tools list for original implementation
            tool = None
            for t in self.tools:
                if t["name"] == tool_name:
                    tool = t
                    break

            if not tool:
                print(f"ERROR: Tool '{tool_name}' not found in main tools list")
                raise ValueError(f"Tool '{tool_name}' not found")

            print(f"DEBUG: Tool found in main tools list, calling original implementation")
            # If not handled by enhanced modules, use original implementation
            try:
                original_result = self._execute_original_tool(tool, tool_arguments)
                print(f"DEBUG: Original implementation result: {original_result}")
                return original_result
            except Exception as e:
                print(f"ERROR in _execute_original_tool: {e}")
                import traceback
                traceback.print_exc()
                return {"result": {"error": f"Error in original tool implementation: {str(e)}"}}
        except Exception as e:
            print(f"ERROR in handle_tools_call: {e}")
            import traceback
            traceback.print_exc()
            return {"result": {"error": f"Error in handle_tools_call: {str(e)}"}}

    def _execute_original_tool(self, tool: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute original IT Lead tools for backward compatibility"""
        tool_name = tool["name"]

        # IT Lead specific tools
        if tool_name == "assign_task":
            print(f"DEBUG: assign_task called with arguments: {arguments}")
            task_id = arguments.get("task_id", "unknown")
            task_description = arguments.get("task_description", "")
            assignee = arguments.get("assignee", "")
            priority = arguments.get("priority", "medium")
            deadline = arguments.get("deadline", "")

            # Use async assignment - stores task immediately and returns 'submitted' status
            return self._execute_assign_task_async(
                task_id, task_description, assignee if assignee else None,
                priority, deadline, {"tool_call": "assign_task", "original_arguments": arguments}
            )

        elif tool_name == "deploy_product":
            return self._execute_deploy_product(arguments)

        elif tool_name == "review_code":
            pull_request_id = arguments.get("pull_request_id", "unknown")
            code_diff = arguments.get("code_diff", "")
            reviewer = arguments.get("reviewer", "auto")

            # Simulate code review process
            # In a real implementation, this would call an LLM to review the code
            review_result = self._perform_code_review(code_diff)

            result = {
                "pull_request_id": pull_request_id,
                "reviewer": reviewer,
                "status": "completed",
                "review_summary": review_result
            }

            # Store the review task in the database
            if self.task_storage:
                self.task_storage.store_received_task(
                    task_id=f"review-{pull_request_id}",
                    title=f"Code Review: PR #{pull_request_id}",
                    description=f"Review code changes for PR #{pull_request_id}",
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to=reviewer if reviewer else "unassigned",
                    priority="medium",
                    source_server="internal",
                    metadata={"tool_call": "review_code", "original_arguments": arguments},
                    status="received",
                    status_reason="Code review requested"
                )

            print(f"Completed code review for PR #{pull_request_id}")
            return {"result": result}

        elif tool_name == "generate_project_plan":
            requirements = arguments.get("requirements", "")
            team_size = arguments.get("team_size", 3)
            timeline_weeks = arguments.get("timeline_weeks", 8)

            # Generate a project plan using the LLM
            plan = self._generate_project_plan(requirements, team_size, timeline_weeks)

            result = {
                "requirements": requirements,
                "team_size": team_size,
                "timeline_weeks": timeline_weeks,
                "project_plan": plan
            }

            # Store the project plan task in the database
            if self.task_storage:
                self.task_storage.store_received_task(
                    task_id=f"plan-{int(time.time())}",
                    title="Project Plan Generation",
                    description=f"Generate project plan for: {requirements[:100]}...",
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to="system",
                    priority="high",
                    source_server="internal",
                    metadata={"tool_call": "generate_project_plan", "original_arguments": arguments},
                    status="received",
                    status_reason="Project plan generation requested"
                )

            print(f"Generated project plan for requirements: {requirements[:50]}...")
            return {"result": result}

        elif tool_name == "analyze_architecture":
            current_architecture = arguments.get("current_architecture", "")
            requirements = arguments.get("requirements", "")
            constraints = arguments.get("constraints", "")

            # Analyze architecture using the LLM
            analysis = self._analyze_architecture(current_architecture, requirements, constraints)

            result = {
                "current_architecture": current_architecture,
                "requirements": requirements,
                "constraints": constraints,
                "analysis": analysis
            }

            # Store the architecture analysis task in the database
            if self.task_storage:
                self.task_storage.store_received_task(
                    task_id=f"arch-analysis-{int(time.time())}",
                    title="Architecture Analysis",
                    description=f"Analyze architecture: {current_architecture[:100]}...",
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to="system",
                    priority="high",
                    source_server="internal",
                    metadata={"tool_call": "analyze_architecture", "original_arguments": arguments},
                    status="received",
                    status_reason="Architecture analysis requested"
                )

            print(f"Completed architecture analysis for: {current_architecture[:50]}...")
            return {"result": result}

        elif tool_name == "schedule_team_meeting":
            meeting_type = arguments.get("meeting_type", "standup")
            attendees = arguments.get("attendees", [])
            agenda = arguments.get("agenda", "")
            datetime = arguments.get("datetime", "")

            result = {
                "meeting_type": meeting_type,
                "attendees": attendees,
                "agenda": agenda,
                "datetime": datetime,
                "status": "scheduled",
                "message": f"{meeting_type.title()} meeting scheduled for {datetime}"
            }

            # Store the meeting scheduling task in the database
            if self.task_storage:
                self.task_storage.store_received_task(
                    task_id=f"meeting-{int(time.time())}",
                    title=f"Team Meeting: {meeting_type}",
                    description=f"Schedule {meeting_type} meeting for {datetime}",
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to="organizer",
                    priority="medium",
                    source_server="internal",
                    metadata={"tool_call": "schedule_team_meeting", "original_arguments": arguments},
                    status="received",
                    status_reason="Team meeting scheduled"
                )

            print(f"Scheduled {meeting_type} meeting for {datetime} with {len(attendees)} attendees")
            return {"result": result}

        elif tool_name == "track_task_progress":
            task_ids = arguments.get("task_ids", [])
            include_details = arguments.get("include_details", False)

            # If no task_ids provided, fetch all tasks from the database
            if not task_ids and self.task_storage:
                all_tasks = self.task_storage.get_all_tasks()
                progress_data = []
                for task in all_tasks:
                    progress_data.append({
                        "task_id": task["task_id"],
                        "title": task["title"],
                        "description": task["description"],
                        "progress_percentage": self._calculate_progress_from_status(task["status"]),
                        "status": task["status"],
                        "assigned_to": task["assigned_to"],
                        "priority": task["priority"],
                        "created_at": task["created_at"],
                        "updated_at": task["updated_at"]
                    })
            else:
                # Simulate tracking specific task progress
                progress_data = []
                for task_id in task_ids:
                    progress_data.append({
                        "task_id": task_id,
                        "progress_percentage": 75,  # Simulated progress
                        "status": "in_progress",
                        "estimated_completion": "2023-12-31T10:00:00Z"
                    })

            result = {
                "tracked_tasks": progress_data,
                "summary": {
                    "total_tasks": len(progress_data),
                    "completed": len([t for t in progress_data if t.get("status") == "completed"]),
                    "in_progress": len([t for t in progress_data if t.get("status") == "in_progress"]),
                    "pending": len([t for t in progress_data if t.get("status") == "pending"])
                }
            }

            # Store the task tracking task in the database
            if self.task_storage:
                self.task_storage.store_received_task(
                    task_id=f"tracking-{int(time.time())}",
                    title="Task Progress Tracking",
                    description=f"Track progress for {len(task_ids)} tasks: {', '.join(task_ids[:5])}{'...' if len(task_ids) > 5 else 'all tasks'}",
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to="system",
                    priority="low",
                    source_server="internal",
                    metadata={"tool_call": "track_task_progress", "original_arguments": arguments},
                    status="received",
                    status_reason="Task progress tracking requested"
                )

            print(f"Tracked progress for {len(task_ids) if task_ids else len(progress_data)} tasks")
            return {"result": result}

        elif tool_name == "get_all_tasks":
            print(f"DEBUG: get_all_tasks called with arguments: {arguments}")
            status_filter = arguments.get("status_filter")
            limit = arguments.get("limit")

            # Retrieve tasks from the database
            if self.task_storage:
                print(f"DEBUG: Task storage is available, attempting to retrieve tasks")
                try:
                    if status_filter:
                        print(f"DEBUG: Getting tasks with status filter: {status_filter}")
                        tasks = self.task_storage.get_tasks_by_status(status_filter)
                    else:
                        print(f"DEBUG: Getting all tasks")
                        tasks = self.task_storage.get_all_tasks()

                    print(f"DEBUG: Retrieved {len(tasks) if tasks else 0} tasks from database")

                    # Apply limit if specified
                    if limit and isinstance(limit, int) and limit > 0:
                        print(f"DEBUG: Applying limit of {limit}")
                        tasks = tasks[:limit]

                    # Format tasks for response
                    formatted_tasks = []
                    for task in tasks:
                        print(f"DEBUG: Formatting task {task.get('task_id', 'unknown')}")
                        formatted_task = {
                            "task_id": task["task_id"],
                            "title": task["title"],
                            "description": task["description"],
                            "status": task["status"],
                            # the board shows this under the title: without it a
                            # needs_revision row is just a red chip and a shrug
                            "status_reason": task.get("status_reason") or "",
                            "assigned_to": task["assigned_to"],
                            "priority": task["priority"],
                            "deadline": task["deadline"],
                            "created_at": task["created_at"],
                            "updated_at": task["updated_at"],
                            "progress_percentage": self._calculate_progress_from_status(task["status"])
                        }
                        # Include metadata if available (contains git_url, storage_type, etc.)
                        if task.get("metadata"):
                            formatted_task["metadata"] = task["metadata"]
                        formatted_tasks.append(formatted_task)

                    result = {
                        "tasks": formatted_tasks,
                        "total_count": len(formatted_tasks),
                        "status_filter": status_filter
                    }

                    print(f"DEBUG: Successfully retrieved and formatted {len(formatted_tasks)} tasks from database")
                    return {"result": result}
                except Exception as e:
                    print(f"ERROR in get_all_tasks: {e}")
                    import traceback
                    traceback.print_exc()
                    return {"result": {"tasks": [], "total_count": 0, "error": f"Error retrieving tasks: {str(e)}"}}
            else:
                print("ERROR: Task storage is not available in get_all_tasks")
                return {"result": {"tasks": [], "total_count": 0, "error": "Task storage not available"}}

        # Add implementation for list_deployments - proxy to DevOps Engineer via MCP
        elif tool_name == "list_deployments":
            status_filter = arguments.get("status_filter", "running")
            print(f"📋 list_deployments called with status_filter={status_filter}")

            # Call DevOps Engineer's list_deployments tool via MCP directly
            # DevOps is typically at port 3071
            devops_endpoint = "http://0.0.0.0:3071/mcp"
            print(f"📞 Calling DevOps Engineer at {devops_endpoint}")
            try:
                response = requests.post(
                    devops_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": "list-deployments",
                        "method": "tools/call",
                        "params": {
                            "name": "list_deployments",
                            "arguments": {"status_filter": status_filter}
                        }
                    },
                    timeout=30
                )
                
                if response.status_code == 200:
                    result = response.json()
                    deployments = result.get('result', {}).get('deployments', [])
                    print(f"✅ DevOps returned {len(deployments)} deployments")
                    return result.get("result", {"deployments": deployments, "count": len(deployments)})
                else:
                    print(f"❌ DevOps returned status {response.status_code}")
                    return {
                        "result": {
                            "error": f"DevOps Engineer returned status {response.status_code}",
                            "deployments": [],
                            "count": 0
                        }
                    }
            except requests.RequestException as e:
                print(f"❌ Failed to call DevOps Engineer: {e}")
                return {
                    "result": {
                        "error": f"Failed to call DevOps Engineer: {str(e)}",
                        "deployments": [],
                        "count": 0
                    }
                }

        # Add implementation for stop_deployment - proxy to DevOps Engineer via MCP
        elif tool_name == "stop_deployment":
            task_id = arguments.get("task_id")
            print(f"🛑 stop_deployment called with task_id={task_id}")

            devops_endpoint = "http://0.0.0.0:3071/mcp"
            try:
                response = requests.post(
                    devops_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": "stop-deployment",
                        "method": "tools/call",
                        "params": {
                            "name": "stop_deployment",
                            "arguments": {"task_id": task_id}
                        }
                    },
                    timeout=30
                )

                if response.status_code == 200:
                    result = response.json()
                    print(f"✅ DevOps stop_deployment response: {result}")
                    return result.get("result", {})
                else:
                    return {"result": {"error": f"DevOps Engineer returned status {response.status_code}"}}
            except requests.RequestException as e:
                return {"result": {"error": f"Failed to call DevOps Engineer: {str(e)}"}}

        # Add implementation for start_deployment - proxy to DevOps Engineer via MCP
        elif tool_name == "start_deployment":
            container_id = arguments.get("container_id")
            print(f"▶️ start_deployment called with container_id={container_id}")

            devops_endpoint = "http://0.0.0.0:3071/mcp"
            try:
                response = requests.post(
                    devops_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": "start-deployment",
                        "method": "tools/call",
                        "params": {
                            "name": "start_deployment",
                            "arguments": {"container_id": container_id}
                        }
                    },
                    timeout=30
                )

                if response.status_code == 200:
                    result = response.json()
                    print(f"✅ DevOps start_deployment response: {result}")
                    return result.get("result", {})
                else:
                    return {"result": {"error": f"DevOps Engineer returned status {response.status_code}"}}
            except requests.RequestException as e:
                return {"result": {"error": f"Failed to call DevOps Engineer: {str(e)}"}}

        # Add implementation for delete_deployment - proxy to DevOps Engineer via MCP
        elif tool_name == "delete_deployment":
            container_id = arguments.get("container_id")
            print(f"🗑️ delete_deployment called with container_id={container_id}")

            devops_endpoint = "http://0.0.0.0:3071/mcp"
            try:
                response = requests.post(
                    devops_endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": "delete-deployment",
                        "method": "tools/call",
                        "params": {
                            "name": "delete_deployment",
                            "arguments": {"container_id": container_id}
                        }
                    },
                    timeout=30
                )

                if response.status_code == 200:
                    result = response.json()
                    print(f"✅ DevOps delete_deployment response: {result}")
                    return result.get("result", {})
                else:
                    return {"result": {"error": f"DevOps Engineer returned status {response.status_code}"}}
            except requests.RequestException as e:
                return {"result": {"error": f"Failed to call DevOps Engineer: {str(e)}"}}

        elif tool_name == "delete_task":
            task_id = arguments.get("task_id")
            if not task_id:
                return {"result": {"success": False, "error": "task_id is required"}}
            
            if self.task_storage:
                try:
                    success = self.task_storage.delete_task(task_id)
                    if success:
                        print(f"Successfully deleted task: {task_id}")
                        return {"result": {"success": True, "message": f"Task {task_id} has been deleted"}}
                    else:
                        print(f"Failed to delete task: {task_id}")
                        return {"result": {"success": False, "error": f"Failed to delete task {task_id}"}}
                except Exception as e:
                    import traceback
                    print(f"ERROR deleting task {task_id}: {e}")
                    traceback.print_exc()
                    return {"result": {"success": False, "error": str(e)}}
            else:
                return {"result": {"success": False, "error": "Task storage not available"}}
        elif tool_name == "resolve_permission":
            mgr = getattr(self, "task_assignment_manager", None)
            if not mgr:
                return {"result": {"error": "task assignment manager unavailable"}}
            return {"result": mgr.resolve_permission(
                arguments.get("task_id"), arguments.get("decision", "reject"))}

        elif tool_name == "get_task_history":
            task_id = arguments.get("task_id")
            if not task_id:
                return {"result": {"error": "task_id is required"}}

            # Retrieve task history from the database
            if self.task_storage:
                try:
                    # Get the specific task
                    task = self.task_storage.get_task(task_id)
                    
                    if not task:
                        return {"result": {"error": f"Task {task_id} not found"}}
                    
                    # Format the history with human-readable timestamps
                    history_entries = []
                    status_history = task.get("status_history", [])
                    
                    if isinstance(status_history, str):
                        import json
                        status_history = json.loads(status_history)
                    
                    for entry in status_history:
                        timestamp = entry.get("timestamp", 0)
                        history_entries.append({
                            "status": entry.get("status", "unknown"),
                            "reason": entry.get("reason", ""),
                            "timestamp": timestamp,
                            "datetime": time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(timestamp)) if timestamp else None
                        })
                    
                    # Add timestamp fields from the task
                    activity = []
                    try:
                        activity = self.task_storage.get_task_activity(task_id) or []
                    except Exception:
                        activity = []
                    md = task.get("metadata") or {}
                    if isinstance(md, str):
                        try:
                            md = json.loads(md)
                        except Exception:
                            md = {}
                    # binary artifact (artifact_kind=binary): url + sha256 +
                    # size, published by the pipeline into ARTIFACTS_DIR;
                    # the .zip sibling (zip_url) is for browsers that block
                    # direct .apk downloads (MIUI) - absent on old tasks
                    _artifact = None
                    if isinstance(md, dict) and md.get("artifact_url"):
                        from ..utils.artifact_publish import absolute_artifact_url
                        _artifact = {
                            "kind": md.get("artifact_kind"),
                            "subtype": md.get("artifact_subtype") or None,
                            "filename": md.get("artifact_filename"),
                            "url": md.get("artifact_url"),
                            "sha256": md.get("artifact_sha256"),
                            "size": md.get("artifact_size"),
                            "zip_url": md.get("artifact_zip_url"),
                            "zip_sha256": md.get("artifact_zip_sha256"),
                            # absolute urls (same env-driven base as the bell
                            # page): sendable to a phone; relative hrefs above
                            # stay for the proxy. "" on old tasks without a zip
                            "public_url": absolute_artifact_url(md.get("artifact_url")),
                            "public_zip_url": absolute_artifact_url(md.get("artifact_zip_url")),
                        }
                    result = {
                        "task_id": task_id,
                        "title": task.get("title", ""),
                        "current_status": task.get("status", "unknown"),
                        "submitter": task.get("submitter", "unknown"),
                        "submitter_type": task.get("submitter_type", "unknown"),
                        "transport_channel": task.get("transport_channel", "unknown"),
                        "assigned_to": task.get("assigned_to", "unassigned"),
                        "created_at": task.get("created_at"),
                        "updated_at": task.get("updated_at"),
                        "assigned_at": task.get("assigned_at"),
                        "started_at": task.get("started_at"),
                        "completed_at": task.get("completed_at"),
                        "status_history": history_entries,
                        "activity": activity,
                        "pending_permission": md.get("pending_permission"),
                        "screenshots": md.get("screenshots"),
                        "artifact": _artifact,
                        "total_status_changes": len(history_entries)
                    }
                    
                    return {"result": result}
                except Exception as e:
                    print(f"ERROR in get_task_history: {e}")
                    import traceback
                    traceback.print_exc()
                    return {"result": {"error": f"Error retrieving task history: {str(e)}"}}
            else:
                return {"result": {"error": "Task storage not available"}}

        elif tool_name == "check_agent_task_status":
            task_id = arguments.get("task_id", "")
            assigned_agent = arguments.get("assigned_agent", "")
            
            # If no agent specified, try to get it from the database
            if not assigned_agent and self.task_storage:
                try:
                    task = self.task_storage.get_task(task_id)
                    if task:
                        assigned_agent = task.get("assigned_to", "")
                except Exception as e:
                    print(f"Error getting task from database: {e}")
            
            if not task_id:
                return {"result": {"error": "task_id is required"}}
            
            if not assigned_agent:
                return {"result": {"error": "assigned_agent is required (either provide it or ensure task exists in database)"}}
            
            # Use the agent status checker to query the agent
            if self.agent_status_checker:
                try:
                    result = self.agent_status_checker.check_task_status_with_agent(task_id, assigned_agent)
                    return {"result": result}
                except Exception as e:
                    print(f"Error checking agent task status: {e}")
                    import traceback
                    traceback.print_exc()
                    return {"result": {"error": f"Error checking agent status: {str(e)}"}}
            else:
                return {"result": {"error": "Agent status checker not available"}}

        # Handle registry tools by calling their respective handlers
        elif tool_name == "registry/register":
            return self.handle_register_service(arguments, "temp_id_for_tool_call")
        elif tool_name == "registry/list":
            return self.handle_list_services(arguments, "temp_id_for_tool_call")
        elif tool_name == "registry/unregister":
            return self.handle_unregister_service(arguments, "temp_id_for_tool_call")

        # For any other tools, return a generic response
        return {"result": f"Executed tool '{tool_name}' with arguments: {arguments}"}

    def _execute_assign_task_async(self, task_id: str, task_description: str,
                                   assignee: str, priority: str, deadline: str,
                                   arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute task assignment asynchronously - stores task immediately and returns 'submitted' status"""
        print(f"⏳ _execute_assign_task_async called for task {task_id}")
        print(f"   Task description: {task_description[:100]}...")
        print(f"   Assignee: {assignee}")
        print(f"   Arguments metadata: {arguments.get('metadata', {})}")

        # Concurrency guard: a second pipeline on the same task id would race
        # for the same build workspace and deploy route (postmortem
        # task-1794842620157: reassign during an active rework). Checked here,
        # BEFORE the row is re-stored as 'submitted'.
        try:
            existing = self.task_storage.get_task(task_id) if self.task_storage else None
            if existing and existing.get("status") in ("in_progress", "review",
                                                       "rework_in_progress",
                                                       "awaiting_input"):
                msg = (f"task {task_id} already has an active pipeline "
                       f"(status={existing.get('status')}); wait for it to finish, "
                       f"or request rework once it is done")
                print(f"⛔ {msg}")
                return {"error": msg, "success": False, "rejected": True}
            if existing and existing.get("status") == "submitted":
                # fresh 'submitted' = a pipeline is in flight; a stale one is a
                # crashed run and may legitimately be re-assigned
                from datetime import datetime as _dt
                try:
                    age_min = (_dt.now() - _dt.fromisoformat(
                        str(existing.get("updated_at"))[:19])).total_seconds() / 60
                except Exception:
                    age_min = 999
                if age_min < 15:
                    msg = f"task {task_id} was submitted {age_min:.0f} min ago and is still processing"
                    print(f"⛔ {msg}")
                    return {"error": msg, "success": False, "rejected": True}
        except Exception as e:
            print(f"⚠️ concurrency guard check failed: {e}")

        # Store the task in the database with 'submitted' status first
        if self.task_storage:
            print(f"💾 Storing task {task_id} with 'submitted' status (async mode)")
            try:
                success = self.task_storage.store_received_task(
                    task_id=task_id,
                    title=human_title(task_id, task_description),
                    description=task_description,
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to=assignee if assignee else "unassigned",
                    priority=priority,
                    deadline=deadline if deadline else None,  # Pass None for empty deadline
                    source_server="internal",
                    metadata={"tool_call": "assign_task", "original_arguments": arguments},
                    status="submitted",
                    status_reason="Task submitted for processing, LLM planning in progress"
                )
                print(f"✅ Task stored with 'submitted' status: {success}")
            except Exception as e:
                print(f"❌ Error storing task with 'submitted' status: {e}")
                import traceback
                traceback.print_exc()
        else:
            print("❌ task_storage is None, cannot store task")

        # Start background thread for LLM planning and forwarding
        # Pass arguments so background thread has access to metadata (including deploy_after_implementation)
        print(f"🚀 Starting background thread for task {task_id}")
        threading.Thread(
            target=self._background_task_processing,
            args=(task_id, task_description, assignee, arguments),
            daemon=True
        ).start()

        return {
            "result": {
                "task_id": task_id,
                "assigned_to": assignee,
                "priority": priority,
                "deadline": deadline,
                "status": "submitted",
                "message": f"Task '{task_id}' submitted for processing. LLM planning and routing in background."
            }
        }

    def _execute_deploy_product(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Deployments tab «Задеплоить»: validations in product_deploy, then
        the task goes through the very assign path POST /api/tasks/assign
        uses (assign_task -> _execute_assign_task_async), so the pipeline
        treats a button-created deploy exactly like a hand-written one."""
        from ..utils import product_deploy

        def create_task(task_id, title, description, context):
            base_arguments = {
                "task_id": task_id,
                "task_description": f"{title}\n\n{description}",
                "assignee": "IT Lead",
                "priority": "medium",
                "metadata": {
                    "product_id": context.get("product_id"),
                    "deploy_after_implementation": context.get(
                        "deploy_after_implementation", False),
                    "spec_first": context.get("spec_first", False),
                    "visual_assets": context.get("visual_assets"),
                },
            }
            return self._execute_assign_task_async(
                task_id, base_arguments["task_description"], "IT Lead",
                "medium", "",
                {"tool_call": "assign_task", "original_arguments": base_arguments})

        try:
            return product_deploy.deploy_product(
                self.task_storage.connection, int(arguments.get("id", 0)),
                create_task=create_task)
        except Exception as e:
            return {"success": False, "code": 502, "error": str(e)[:300]}

    def _background_task_processing(self, task_id: str, task_description: str, assignee: str, arguments: Dict[str, Any] = None):
        """Background thread to run LLM planning and forward task to appropriate agent"""
        try:
            print(f"DEBUG: Background task processing started for {task_id}")

            # Use ThreadPoolExecutor for the blocking LLM call
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    self._run_llm_planning_and_forward,
                    task_id, task_description, assignee, arguments
                )
                result = future.result(timeout=900)  # 15 minute timeout for LLM planning + forwarding (matches RE's max timeout)

            print(f"DEBUG: Background task processing completed for {task_id}: {result}")

        except Exception as e:
            print(f"ERROR in background task processing for {task_id}: {e}")
            import traceback
            traceback.print_exc()

    def _run_llm_planning_and_forward(self, task_id: str, task_description: str, assignee: str, arguments: Dict[str, Any] = None):
        """Run LLM planning and forward task - called from background thread"""
        try:
            if not self.task_assignment_manager:
                print(f"DEBUG: Task assignment manager not available for {task_id}")
                return {"error": "Task assignment manager unavailable"}

            # Run the full assignment process with original arguments to preserve metadata
            metadata = {"tool_call": "assign_task_async", "async_mode": True}
            if arguments:
                metadata["original_arguments"] = arguments

            assignment_result = self.task_assignment_manager.assign_and_forward_task(
                task_id=task_id,
                task_description=task_description,
                assignee=assignee if assignee else None,
                priority="medium",
                deadline=None,
                metadata=metadata
            )

            print(f"DEBUG: LLM planning completed for {task_id}: {assignment_result.get('status', 'unknown')}")
            return assignment_result

        except Exception as e:
            print(f"ERROR in LLM planning for {task_id}: {e}")
            import traceback
            traceback.print_exc()
            return {"error": str(e)}

    def _execute_simple_assign_task(self, task_id: str, task_description: str,
                                    assignee: str, priority: str, deadline: str,
                                    arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute simple task assignment (fallback when task assignment manager is unavailable)"""
        result = {
            "task_id": task_id,
            "assigned_to": assignee,
            "priority": priority,
            "deadline": deadline,
            "status": "assigned",
            "message": f"Task '{task_id}' assigned to {assignee} with priority {priority}"
        }

        # Store the task in the database
        if self.task_storage:
            print(f"DEBUG: Attempting to store task {task_id} in database (simple mode)")
            try:
                success = self.task_storage.store_received_task(
                    task_id=task_id,
                    title=human_title(task_id, task_description),
                    description=task_description,
                    submitter="api_user",
                    submitter_type="api",
                    transport_channel="streamable-http",
                    assigned_to=assignee if assignee else "unassigned",
                    priority=priority,
                    deadline=deadline,
                    source_server="internal",
                    metadata={"tool_call": "assign_task", "original_arguments": arguments},
                    status="received",
                    status_reason="Task assigned via assign_task tool (simple mode)"
                )
                print(f"DEBUG: store_received_task returned: {success}")
            except Exception as e:
                print(f"DEBUG: Error storing task in database: {e}")
                import traceback
                traceback.print_exc()
        else:
            print("DEBUG: task_storage is None, cannot store task")

        # CRITICAL FIX: Forward task to proper agent via task_assignment_manager
        # This ensures LLM planning happens and task is routed correctly
        if self.task_assignment_manager:
            print(f"🚀 Forwarding task {task_id} via task_assignment_manager...")
            try:
                # Preserve original arguments including deploy_after_implementation flag
                metadata = {"tool_call": "assign_task", "original_arguments": arguments}
                
                assignment_result = self.task_assignment_manager.assign_and_forward_task(
                    task_id=task_id,
                    task_description=task_description,
                    assignee=assignee if assignee != "IT Lead" else None,  # Let routing engine decide
                    priority=priority,
                    deadline=deadline if deadline else None,
                    metadata=metadata
                )
                
                print(f"✅ Task {task_id} forwarding result: {assignment_result.get('status', 'unknown')}")
                result["forwarding_result"] = assignment_result
            except Exception as e:
                print(f"❌ Error forwarding task {task_id}: {e}")
                import traceback
                traceback.print_exc()
        else:
            print(f"⚠️  task_assignment_manager not available for task {task_id}")

        print(f"Assigned task (simple mode): {task_id} to {assignee}, priority: {priority}, deadline: {deadline}")
        return {"result": result}

    def _perform_code_review(self, code_diff: str) -> str:
        """Perform code review using the LLM"""
        try:
            # Create a prompt for the LLM to review the code
            prompt = f"""
            Please review the following code changes and provide feedback:

            Code Diff:
            {code_diff}

            Provide feedback on:
            1. Code quality and best practices
            2. Potential bugs or issues
            3. Suggestions for improvement
            4. Security concerns if any
            """

            # Call the LLM to perform the review
            response = self._call_llm(prompt)
            return response

        except Exception as e:
            print(f"Error performing code review: {e}")
            return f"Code review failed: {str(e)}"

    def _generate_project_plan(self, requirements: str, team_size: int, timeline_weeks: int) -> str:
        """Generate a project plan using the LLM"""
        try:
            prompt = f"""
            Generate a detailed project plan based on the following requirements:

            Requirements:
            {requirements}

            Team Size: {team_size} members
            Timeline: {timeline_weeks} weeks

            Include:
            1. Phases and milestones
            2. Task breakdown
            3. Resource allocation
            4. Risk assessment
            5. Dependencies
            """

            response = self._call_llm(prompt)
            return response

        except Exception as e:
            print(f"Error generating project plan: {e}")
            return f"Project plan generation failed: {str(e)}"

    def _analyze_architecture(self, current_architecture: str, requirements: str, constraints: str) -> str:
        """Analyze software architecture using the LLM"""
        try:
            prompt = f"""
            Analyze the following software architecture and provide suggestions for improvements:

            Current Architecture:
            {current_architecture}

            Requirements:
            {requirements}

            Constraints:
            {constraints}

            Provide analysis on:
            1. Scalability
            2. Performance
            3. Security
            4. Maintainability
            5. Technology choices
            6. Suggested improvements
            """

            response = self._call_llm(prompt)
            return response

        except Exception as e:
            print(f"Error analyzing architecture: {e}")
            return f"Architecture analysis failed: {str(e)}"

    def _call_llm(self, prompt: str) -> str:
        """Call the LLM with the given prompt"""
        try:
            headers = {
                "Content-Type": "application/json"
            }

            data = {
                "model": self.llm_model,
                "messages": [
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.7
            }

            response = requests.post(self.llm_provider_url, headers=headers, json=data, timeout=1200)

            if response.status_code == 200:
                result = response.json()
                # Extract the content from the response
                if "choices" in result and len(result["choices"]) > 0:
                    return result["choices"][0]["message"]["content"]
                else:
                    return "LLM response format not recognized"
            else:
                print(f"LLM API call failed with status {response.status_code}: {response.text}")
                return f"LLM call failed: {response.status_code}"

        except Exception as e:
            print(f"Error calling LLM: {e}")
            return f"LLM call failed: {str(e)}"

    def handle_resources_list(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle resources/list request"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        # Extract pagination parameters if provided
        pagination = params.get("pagination", {})
        cursor = pagination.get("cursor")
        limit = min(pagination.get("limit", len(self.resources)), 100)  # Cap at 100

        # Apply pagination
        if cursor:
            # In a real implementation, cursor would be used to resume listing
            # For simplicity, we'll return all resources
            pass

        # Return resources with pagination info
        return {
            "resources": self.resources[:limit],
            "pagination": {
                "hasMore": len(self.resources) > limit,
                "nextCursor": f"cursor_{limit}" if len(self.resources) > limit else None
            } if limit < len(self.resources) else {}
        }

    def handle_resources_read(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle resources/read request"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        uri = params.get("uri")

        # Find the resource
        resource = None
        for r in self.resources:
            if r["uri"] == uri:
                resource = r
                break

        if not resource:
            raise ValueError(f"Resource '{uri}' not found")

        # Return resource content
        return self._read_resource(resource)

    def _read_resource(self, resource: Dict[str, Any]) -> Dict[str, Any]:
        """Read content from a specific resource"""
        uri = resource["uri"]

        # Handle dynamic task status resources: it-lead://resource/task-status/{task_id}
        if uri.startswith("it-lead://resource/task-status/"):
            task_id = uri.split("/")[-1]
            return self._read_task_status_resource(task_id, uri)

        # IT Lead specific resources
        if uri == "it-lead://resource/team-status":
            # In a real implementation, this would fetch actual team status
            # For now, return simulated data
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "team_size": 5,
                        "active_projects": 3,
                        "overall_velocity": 25,
                        "current_bottlenecks": ["dependency_resolution", "code_review_backlog"],
                        "upcoming_milestones": ["release_v1.2", "security_audit"],
                        "team_health": "good"
                    }, indent=2)
                }]
            }

        elif uri == "it-lead://resource/project-plan":
            # In a real implementation, this would fetch actual project plan
            # For now, return simulated data
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "project_name": "New Feature Development",
                        "start_date": "2023-10-01",
                        "end_date": "2024-01-15",
                        "milestones": [
                            {"name": "Requirements Gathering", "date": "2023-10-15", "status": "completed"},
                            {"name": "Design Phase", "date": "2023-11-01", "status": "in_progress"},
                            {"name": "Development Phase", "date": "2023-12-15", "status": "pending"},
                            {"name": "Testing Phase", "date": "2024-01-01", "status": "pending"},
                            {"name": "Deployment", "date": "2024-01-15", "status": "pending"}
                        ],
                        "team_allocation": {
                            "backend_developers": 2,
                            "frontend_developers": 2,
                            "qa_engineers": 1
                        }
                    }, indent=2)
                }]
            }

        elif uri == "it-lead://resource/architecture-document":
            # In a real implementation, this would fetch actual architecture doc
            # For now, return simulated data
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "architecture_style": "Microservices",
                        "components": [
                            {"name": "API Gateway", "technology": "Express.js", "responsibilities": ["routing", "authentication"]},
                            {"name": "User Service", "technology": "Node.js", "responsibilities": ["user management", "authentication"]},
                            {"name": "Order Service", "technology": "Python", "responsibilities": ["order processing", "inventory"]},
                            {"name": "Payment Service", "technology": "Java", "responsibilities": ["payment processing", "billing"]}
                        ],
                        "data_store": {
                            "primary_database": "PostgreSQL",
                            "cache": "Redis",
                            "message_queue": "RabbitMQ"
                        },
                        "deployment": {
                            "infrastructure": "Docker + Kubernetes",
                            "cloud_provider": "AWS",
                            "monitoring": "Prometheus + Grafana"
                        }
                    }, indent=2)
                }]
            }

        elif uri == "it-lead://resource/strategic-plan":
            # Return strategic plan resource
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "plan_id": f"strategic-plan-{int(time.time())}",
                        "created_at": time.time(),
                        "tasks": [],
                        "dependencies": {},
                        "timeline": {}
                    }, indent=2)
                }]
            }

        elif uri == "it-lead://resource/quality-dashboard":
            # Return quality dashboard resource
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "dashboard_id": f"quality-dashboard-{int(time.time())}",
                        "created_at": time.time(),
                        "metrics": {
                            "overall_quality_score": 0.85,
                            "pass_rate": 0.92,
                            "average_defect_density": 0.05,
                            "test_coverage": 0.88
                        },
                        "trends": {}
                    }, indent=2)
                }]
            }

        elif uri == "it-lead://resource/progress-report":
            # Return progress report resource
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "report_id": f"progress-report-{int(time.time())}",
                        "created_at": time.time(),
                        "project_status": "on_track",
                        "completed_tasks": 0,
                        "in_progress_tasks": 0,
                        "blocked_tasks": 0,
                        "upcoming_milestones": []
                    }, indent=2)
                }]
            }

        # For any other resources, return a generic response
        return {
            "contents": [{
                "uri": uri,
                "text": f"Content for resource: {uri}"
            }]
        }

    def _read_task_status_resource(self, task_id: str, uri: str) -> Dict[str, Any]:
        """Read task status resource for async task tracking
        
        Args:
            task_id: Task identifier
            uri: Resource URI
            
        Returns:
            Resource content with task status
        """
        if not self.task_storage:
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "error": "Task storage not available",
                        "task_id": task_id
                    }, indent=2)
                }]
            }

        try:
            # Get task from storage
            tasks = self.task_storage.get_all_tasks()
            task = None
            for t in tasks:
                if t.get("task_id") == task_id:
                    task = t
                    break

            if not task:
                return {
                    "contents": [{
                        "uri": uri,
                        "text": json.dumps({
                            "error": f"Task {task_id} not found",
                            "task_id": task_id
                        }, indent=2)
                    }]
                }

            # Build status response
            status_data = {
                "task_id": task_id,
                "status": task.get("status", "unknown"),
                "assigned_to": task.get("assigned_to", "unknown"),
                "priority": task.get("priority", "medium"),
                "title": task.get("title", ""),
                "description": task.get("description", ""),
                "created_at": task.get("created_at"),
                "updated_at": task.get("updated_at"),
                "deadline": task.get("deadline"),
                "metadata": task.get("metadata", {}),
                "async_mode": task.get("metadata", {}).get("async_mode", False),
                "tool_to_invoke": task.get("metadata", {}).get("tool_to_invoke"),
                "notification_sent": task.get("metadata", {}).get("notification_sent", False),
                "agent_endpoint": task.get("metadata", {}).get("agent_endpoint")
            }

            # Include status history if available
            if "status_history" in task:
                status_data["status_history"] = task["status_history"]

            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps(status_data, indent=2, default=str)
                }]
            }

        except Exception as e:
            return {
                "contents": [{
                    "uri": uri,
                    "text": json.dumps({
                        "error": f"Failed to retrieve task status: {str(e)}",
                        "task_id": task_id
                    }, indent=2)
                }]
            }

    def handle_prompts_list(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle prompts/list request"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        # Extract pagination parameters if provided
        pagination = params.get("pagination", {})
        cursor = pagination.get("cursor")
        limit = min(pagination.get("limit", len(self.prompts)), 100)  # Cap at 100

        # Apply pagination
        if cursor:
            # In a real implementation, cursor would be used to resume listing
            # For simplicity, we'll return all prompts
            pass

        # Return prompts with pagination info
        return {
            "prompts": self.prompts[:limit],
            "pagination": {
                "hasMore": len(self.prompts) > limit,
                "nextCursor": f"cursor_{limit}" if len(self.prompts) > limit else None
            } if limit < len(self.prompts) else {}
        }

    def handle_prompts_get(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle prompts/get request"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        prompt_name = params.get("name")
        prompt_arguments = params.get("arguments", {})

        # Find the prompt
        prompt = None
        for p in self.prompts:
            if p["name"] == prompt_name:
                prompt = p
                break

        if not prompt:
            raise ValueError(f"Prompt '{prompt_name}' not found")

        # Return resolved prompt
        return self._resolve_prompt(prompt, prompt_arguments)

    def _resolve_prompt(self, prompt: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Resolve a prompt with given arguments"""
        prompt_name = prompt["name"]

        # IT Lead specific prompts
        if prompt_name == "task_assignment_prompt":
            task_description = arguments.get("task_description", "No description provided")
            assignee = arguments.get("assignee", "Not specified")
            deadline = arguments.get("deadline", "No deadline specified")

            resolved_text = f"""
            TASK ASSIGNMENT

            Task: {task_description}
            Assigned to: {assignee}
            Deadline: {deadline}

            Instructions:
            1. Review the task requirements carefully
            2. Break down the task into smaller subtasks if needed
            3. Estimate the time required for each subtask
            4. Start working on the task and provide regular updates
            5. Reach out if you encounter any blockers
            """
            return {
                "contents": [{
                    "type": "text",
                    "text": resolved_text
                }]
            }

        elif prompt_name == "code_review_prompt":
            code_diff = arguments.get("code_diff", "No code provided")
            review_guidelines = arguments.get("review_guidelines", "Follow standard code review practices")

            resolved_text = f"""
            CODE REVIEW REQUEST

            Code to review:
            {code_diff}

            Review Guidelines:
            {review_guidelines}

            Please check for:
            1. Code correctness and logic
            2. Adherence to coding standards
            3. Performance implications
            4. Security vulnerabilities
            5. Test coverage
            6. Documentation completeness
            """
            return {
                "contents": [{
                    "type": "text",
                    "text": resolved_text
                }]
            }

        elif prompt_name == "architecture_advice_prompt":
            current_architecture = arguments.get("current_architecture", "No architecture provided")
            requirements = arguments.get("requirements", "No requirements provided")

            resolved_text = f"""
            ARCHITECTURE ADVICE REQUEST

            Current Architecture:
            {current_architecture}

            Requirements:
            {requirements}

            Please provide advice on:
            1. Scalability improvements
            2. Performance optimizations
            3. Security enhancements
            4. Technology recommendations
            5. Potential risks and mitigation strategies
            """
            return {
                "contents": [{
                    "type": "text",
                    "text": resolved_text
                }]
            }

        # For any other prompts, return a generic response
        return {
            "contents": [{
                "type": "text",
                "text": f"Resolved prompt '{prompt_name}' with arguments: {arguments}"
            }]
        }

    def handle_shutdown(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle shutdown request"""
        print("IT Lead server shutdown request received, preparing to shut down...")
        return {}

    def handle_ping(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle ping request for health check"""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        # Perform custom health checks
        health_status = self._perform_health_checks()

        return {
            "timestamp": time.time(),
            "status": "healthy" if health_status["overall_status"] else "unhealthy",
            "server_type": "IT Lead Agent",
            "health_details": health_status
        }

    def _perform_health_checks(self) -> Dict[str, Any]:
        """Perform custom health checks for the IT Lead server"""
        health_status = {
            "overall_status": True,
            "checks": {},
            "llm_connection": False,
            "registry_connection": False,
            "database_connection": False
        }

        # Check LLM connection
        try:
            import requests
            # Test the LLM provider connection by sending a simple request
            test_prompt = {
                "model": self.llm_model,
                "messages": [{"role": "user", "content": "health check"}],
                "max_tokens": 5
            }
            response = requests.post(self.llm_provider_url, json=test_prompt, timeout=1200)
            health_status["llm_connection"] = response.status_code in [200, 401, 400]  # 401/400 means connection worked but auth/token issue
            health_status["checks"]["llm"] = {
                "status": "healthy" if health_status["llm_connection"] else "unhealthy",
                "message": f"LLM provider connection: {'OK' if health_status['llm_connection'] else 'FAILED'}"
            }
        except Exception as e:
            health_status["checks"]["llm"] = {
                "status": "unhealthy",
                "message": f"LLM provider connection failed: {str(e)}"
            }

        # Check registry connection if enabled
        if self.enable_registry:
            try:
                # Check if we can access the registry
                if hasattr(self, 'service_registry') and self.service_registry:
                    # Try to list services as a basic registry connectivity test
                    services = self.service_registry.list_services()
                    health_status["registry_connection"] = True
                    health_status["checks"]["registry"] = {
                        "status": "healthy",
                        "message": f"Registry connection: OK, found {len(services)} services"
                    }
                else:
                    health_status["registry_connection"] = False
                    health_status["checks"]["registry"] = {
                        "status": "unhealthy",
                        "message": "Registry not properly initialized"
                    }
            except Exception as e:
                health_status["checks"]["registry"] = {
                    "status": "unhealthy",
                    "message": f"Registry connection failed: {str(e)}"
                }

        # Check database connection if registry is enabled
        if self.enable_registry and hasattr(self, 'service_registry') and self.service_registry:
            try:
                # Try to list services as a basic DB connectivity test
                services = self.service_registry.list_services()
                health_status["database_connection"] = True
                health_status["checks"]["database"] = {
                    "status": "healthy",
                    "message": f"Database connection: OK, found {len(services)} services"
                }
            except Exception as e:
                health_status["database_connection"] = False
                health_status["checks"]["database"] = {
                    "status": "unhealthy",
                    "message": f"Database connection failed: {str(e)}"
                }

        # Overall status is healthy only if all critical checks pass
        health_status["overall_status"] = (
            health_status["llm_connection"] and
            (not self.enable_registry or health_status["registry_connection"]) and
            (not self.enable_registry or health_status["database_connection"])
        )

        return health_status

    # Registry-specific handlers
    def handle_register_service(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle registry/register request."""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        if not hasattr(self, 'enable_registry') or not self.enable_registry:
            print("❌ Registry functionality is not enabled")
            raise ValueError("Registry functionality is not enabled")

        if not hasattr(self, 'service_registry'):
            print("❌ Service registry is not initialized")
            raise ValueError("Service registry is not initialized")

        # Extract service information from params
        service_info = {
            "id": params.get("id"),
            "name": params.get("name"),
            "description": params.get("description"),
            "endpoint": params.get("endpoint"),
            "capabilities": params.get("capabilities", {}),
            "registered_at": time.time()
        }

        # Validate required fields
        if not all(k in service_info and service_info[k] for k in ["id", "name", "description", "endpoint"]):
            raise ValueError("Missing required fields for service registration")

        # Check if service already exists
        existing_services = self.service_registry.list_services()

        for existing_service in existing_services:
            if existing_service.get("id") == service_info["id"]:
                print(f"⚠️ Service with ID {service_info['id']} already exists, updating...")
                break

        # Register the service
        success = self.service_registry.register_service(service_info)

        if success:
            print(f"✅ Service '{service_info['name']}' registered with ID '{service_info['id']}'")
            return {
                "success": True,
                "service_id": service_info["id"],
                "message": "Service registered successfully"
            }
        else:
            print(f"❌ Failed to register service '{service_info['name']}'")
            return {
                "success": False,
                "message": "Failed to register service"
            }

    def handle_list_services(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle registry/list request."""
        print(f"📋 IT Lead registry list request received")

        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        if not hasattr(self, 'enable_registry') or not self.enable_registry:
            print("❌ Registry functionality is not enabled")
            raise ValueError("Registry functionality is not enabled")

        if not hasattr(self, 'service_registry'):
            print("❌ Service registry is not initialized")
            raise ValueError("Service registry is not initialized")

        # Get filter from params if provided
        filter_param = params.get("filter")

        services = self.service_registry.list_services()

        # Apply filter if provided
        if filter_param:
            filtered_services = []
            for service in services:
                # Check if filter matches any service property
                service_values = [str(v).lower() for v in service.values() if isinstance(v, (str, int))]
                if any(filter_param.lower() in val for val in service_values):
                    filtered_services.append(service)
            services = filtered_services

        print(f"📊 Returning {len(services)} services from IT Lead registry")

        return {
            "services": services,
            "total_count": len(services)
        }

    def handle_unregister_service(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle registry/unregister request."""
        # Handle case where params is None (when no params are provided in the request)
        if params is None:
            params = {}

        if not hasattr(self, 'enable_registry') or not self.enable_registry:
            raise ValueError("Registry functionality is not enabled")

        if not hasattr(self, 'service_registry'):
            raise ValueError("Service registry is not initialized")

        service_id = params.get("id")
        if not service_id:
            raise ValueError("Service ID is required for unregistration")

        success = self.service_registry.unregister_service(service_id)

        if success:
            print(f"✅ Service with ID '{service_id}' unregistered successfully")
            return {
                "success": True,
                "message": "Service unregistered successfully"
            }
        else:
            print(f"❌ Failed to unregister service with ID '{service_id}'")
            return {
                "success": False,
                "message": "Failed to unregister service or service not found"
            }

    def _calculate_progress_from_status(self, status: str) -> int:
        """Calculate progress percentage based on task status"""
        status_map = {
            "completed": 100,
            "done": 100,
            "in_progress": 50,
            "in-progress": 50,
            "assigned": 25,
            "received": 10,
            "submitted": 15,
            "pending": 5,
            "failed": 0,
            "cancelled": 0,
            "canceled": 0
        }
        return status_map.get(status.lower(), 0)