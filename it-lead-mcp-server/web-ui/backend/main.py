"""
Backend API service for MCP Agent Web UI
This service acts as a simple proxy to the IT Lead MCP server

Dynamic Planning Architecture:
- Fetches all agents from MCP registry
- Uses LLM to generate task execution plans
- Routes tasks based on agent capabilities
"""

from pathlib import Path
import asyncio
import json
import logging
import os
_BASE_DIR = os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])
from enum import Enum
from typing import Dict, List, Optional, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import httpx
from datetime import datetime

# Import configuration
import sys
sys.path.insert(0, _BASE_DIR)
from config import get_settings

# Get settings
settings = get_settings()

# Import dynamic planner
try:
    from .dynamic_planner import DynamicPlanner
except ImportError:
    from dynamic_planner import DynamicPlanner

# Import result storage modules - try relative first, then absolute
try:
    from .git_result_storage import get_git_storage
    from .file_result_storage import get_file_storage
    from .result_router import get_result_router
except ImportError:
    try:
        from git_result_storage import get_git_storage
        from file_result_storage import get_file_storage
        from result_router import get_result_router
    except ImportError:
        # If modules are in different location, add to path
        import sys
        sys.path.insert(0, _BASE_DIR + '/it-lead-mcp-server/it_lead_mcp_server/utils')
        from git_result_storage import get_git_storage
        from file_result_storage import get_file_storage
        from result_router import get_result_router

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global planner instance
_planner: Optional[DynamicPlanner] = None

# IT Lead server configuration (from settings)
IT_LEAD_HOST = settings.IT_LEAD_HOST
IT_LEAD_PORT = settings.IT_LEAD_PORT
SHOTS_DIR = os.environ.get("SHOTS_DIR", "/var/www/shots")
# Published binary artifacts (artifact_kind=binary): the built file is copied
# here by the IT-Lead pipeline and served read-only at /artifacts/<task>/<file>
# - same pattern as /shots. Root comes from .env (ARTIFACTS_DIR), not hardcoded.
ARTIFACTS_DIR = os.environ.get("ARTIFACTS_DIR", "/var/www/artifacts")
# Native task attachments (photos etc.): stored on the orchestrator host;
# the coder runs on this same host and receives them as input/ in the
# build workspace - no external hosting, no HTTP round-trips.
TASK_FILES_DIR = os.path.join(_BASE_DIR, "data", "task-files")
IMG_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"}
DEVOPS_HOST = settings.REGISTRY_HOST
DEVOPS_PORT = settings.DEVOPS_PORT

# Store active WebSocket connections for real-time updates
active_connections: List[WebSocket] = []

def get_planner() -> DynamicPlanner:
    """Get or create global planner instance"""
    global _planner

    if _planner is None:
        _planner = DynamicPlanner(
            registry_host=settings.REGISTRY_HOST,
            registry_port=settings.REGISTRY_PORT,
            llm_provider_url=settings.LLM_PROVIDER_URL,
            llm_model=settings.LLM_MODEL
        )

    return _planner

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize the planner on startup"""
    global _planner
    # Planner is lazily initialized on first use
    logger.info("Dynamic Planning System initialized on first use")
    # Product runtime registry backfill (Deployments tab): bind live
    # deploy-task-* containers to their products so the operator sees them as
    # products, not as stray task debris. Best-effort: IT Lead may still be
    # booting; /api/deployments repeats the check before every listing.
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={"jsonrpc": "2.0", "id": "adopt-startup",
                      "method": "tools/call",
                      "params": {"name": "adopt_existing_deployments",
                                 "arguments": {}}})
    except Exception as e:
        logger.info(f"startup adopt_existing_deployments skipped: {e}")
    yield
    # Cleanup on shutdown


app = FastAPI(title="MCP Agent Web UI Backend", version="1.0.0", lifespan=lifespan)

# Visual evidence from the QA/deploy pipeline (V1): PNGs live outside the git
# results repo and are served read-only. Directory is created at startup so the
# mount never fails on a fresh host.
os.makedirs(SHOTS_DIR, exist_ok=True)
app.mount("/shots", StaticFiles(directory=SHOTS_DIR), name="shots")
# Binary artifacts for download (APK etc.): created at startup so the mount
# never fails on a fresh host; per-task dirs are purged with the task.
os.makedirs(ARTIFACTS_DIR, exist_ok=True)
app.mount("/artifacts", StaticFiles(directory=ARTIFACTS_DIR), name="artifacts")

class AgentInfo(BaseModel):
    name: str
    status: str
    last_seen: str
    capabilities: List[str]
    uptime: Optional[str] = None
    version: Optional[str] = None

class TaskAssignment(BaseModel):
    task_id: str
    title: str
    description: str
    assignee: str
    priority: str
    due_date: Optional[str] = None
    context: Optional[dict] = None
    # operator trap 2026-12-12: callers naturally send "metadata" (the MCP
    # tool's name); it used to be silently dropped, so product_id never
    # arrived and product tasks ran greenfield (no PR, no artifact).
    metadata: Optional[dict] = None

class TaskStatusUpdate(BaseModel):
    task_id: str
    status: str
    progress: int
    notes: Optional[str] = None


class ReworkRequest(BaseModel):
    issue_description: str
    additional_comments: Optional[str] = ""
    priority: str = "medium"

class ApprovalType(str, Enum):
    code = "code"
    architecture = "architecture"
    deployment = "deployment"
    requirement = "requirement"
    security = "security"

class ApprovalRequest(BaseModel):
    approval_type: ApprovalType
    request_title: str
    request_context: str
    options: List[dict]
    urgency: str = "medium"
    required_approver_roles: List[str] = []

class RequirementType(str, Enum):
    functional = "functional"
    non_functional = "non_functional"
    security = "security"
    performance = "performance"

class RequirementInput(BaseModel):
    requirement_type: RequirementType
    requirement_text: str
    priority: str = "medium"
    acceptance_criteria: List[str] = []
    attachments: List[str] = []
    stakeholder_context: str = ""
    # P10 п.7: with task_id the submit is a MANUAL ENTRY into step A — the
    # same _requirements_step code path, same skipped-reasons and the same
    # shared clarify pool; no separate quota for the manual path.
    task_id: Optional[str] = None

class FeedbackTarget(str, Enum):
    code = "code"
    documentation = "documentation"
    architecture = "architecture"
    test = "test"
    process = "process"

class FeedbackType(str, Enum):
    positive = "positive"
    constructive = "constructive"
    critical = "critical"
    suggestion = "suggestion"

class Feedback(BaseModel):
    feedback_target: FeedbackTarget
    feedback_type: FeedbackType
    feedback_content: str
    target_reference: str = ""
    suggested_improvement: str = ""
    priority: str = "medium"

class DashboardView(str, Enum):
    executive = "executive"
    manager = "manager"
    technical = "technical"
    quality = "quality"

class ProjectDashboardRequest(BaseModel):
    dashboard_view: DashboardView = DashboardView.manager
    time_range: str = "week"
    project_filters: List[str] = []
    custom_metrics: List[str] = []

async def refresh_agent_status_from_it_lead():
    """Fetch agent status from the registry server directly"""
    global agent_status
    try:
        # Call the registry server directly to get the list of services
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Call the registry server directly (assuming it's on port 3031)
            registry_response = await client.post(
                os.environ.get("MCP_REGISTRY_URL", "http://127.0.0.1:3031/mcp"),
                json={
                    "jsonrpc": "2.0",
                    "id": "list_services",
                    "method": "registry/list",
                    "params": {}
                }
            )

            if registry_response.status_code == 200:
                response_data = registry_response.json()
                logger.info(f"Raw response from registry: {response_data}")

                if "result" in response_data and "services" in response_data["result"]:
                    services = response_data["result"]["services"]
                    
                    # Define the mapping from service names to agent roles
                    agent_mapping = {
                        "requirement": "Requirements Engineer",
                        "requirements": "Requirements Engineer",
                        "implementation engineer": "Implementation Engineer"
                    }
                    
                    # Initialize default agent status
                    agent_status = {
                        "IT Lead": {
                            "name": "IT Lead",
                            "status": "online",  # IT Lead is this server, so it's always online
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["assign_task", "review_code", "generate_project_plan"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp"
                        },
                        "Requirements Engineer": {
                            "name": "Requirements Engineer",
                            "status": "offline",
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["analyze_requirements", "validate_requirements"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": "N/A"
                        },
                        "Implementation Engineer": {
                            "name": "Implementation Engineer",
                            "status": "offline",
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["implement_feature", "generate_code"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": "N/A"
                        }
                    }
                    
                    # Process each service and update agent status
                    for service in services:
                        service_name = service.get("name", "").lower()
                        
                        # Find the matching agent role
                        matched_role = None
                        for keyword, role in agent_mapping.items():
                            if keyword in service_name:
                                matched_role = role
                                break
                        
                        # If we found a matching role, update its status to online
                        if matched_role and matched_role in agent_status:
                            agent_status[matched_role] = {
                                "name": matched_role,
                                "status": "online",
                                "last_seen": datetime.utcnow().isoformat(),
                                "capabilities": service.get("capabilities", {}).get("tools", []),
                                "uptime": "N/A",
                                "version": "N/A",
                                "url": service.get("endpoint", "N/A")
                            }
                    
                    logger.info(f"Updated agent status from registry: {agent_status}")
                else:
                    logger.warning("Registry response doesn't contain expected structure")
                    # Fall back to default status if registry response is malformed
                    agent_status = {
                        "IT Lead": {
                            "name": "IT Lead",
                            "status": "online",
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["assign_task", "review_code", "generate_project_plan"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp"
                        },
                        "Requirements Engineer": {
                            "name": "Requirements Engineer",
                            "status": "offline",
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["analyze_requirements", "validate_requirements"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": "N/A"
                        },
                        "Implementation Engineer": {
                            "name": "Implementation Engineer",
                            "status": "offline",
                            "last_seen": datetime.utcnow().isoformat(),
                            "capabilities": ["implement_feature", "generate_code"],
                            "uptime": "N/A",
                            "version": "N/A",
                            "url": "N/A"
                        }
                    }
            else:
                logger.error(f"Failed to fetch services from registry: {registry_response.status_code}")
                logger.error(f"Response: {registry_response.text}")
                # Fall back to default status if registry call fails
                agent_status = {
                    "IT Lead": {
                        "name": "IT Lead",
                        "status": "online",
                        "last_seen": datetime.utcnow().isoformat(),
                        "capabilities": ["assign_task", "review_code", "generate_project_plan"],
                        "uptime": "N/A",
                        "version": "N/A",
                        "url": f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp"
                    },
                    "Requirements Engineer": {
                        "name": "Requirements Engineer",
                        "status": "offline",
                        "last_seen": datetime.utcnow().isoformat(),
                        "capabilities": ["analyze_requirements", "validate_requirements"],
                        "uptime": "N/A",
                        "version": "N/A",
                        "url": "N/A"
                    },
                    "Implementation Engineer": {
                        "name": "Implementation Engineer",
                        "status": "offline",
                        "last_seen": datetime.utcnow().isoformat(),
                        "capabilities": ["implement_feature", "generate_code"],
                        "uptime": "N/A",
                        "version": "N/A",
                        "url": "N/A"
                    }
                }

    except httpx.RequestError as e:
        logger.error(f"Error connecting to registry server: {str(e)}")
        # Fall back to default status if there's a connection error
        agent_status = {
            "IT Lead": {
                "name": "IT Lead",
                "status": "online",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["assign_task", "review_code", "generate_project_plan"],
                "uptime": "N/A",
                "version": "N/A",
                "url": f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp"
            },
            "Requirements Engineer": {
                "name": "Requirements Engineer",
                "status": "offline",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["analyze_requirements", "validate_requirements"],
                "uptime": "N/A",
                "version": "N/A",
                "url": "N/A"
            },
            "Implementation Engineer": {
                "name": "Implementation Engineer",
                "status": "offline",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["implement_feature", "generate_code"],
                "uptime": "N/A",
                "version": "N/A",
                "url": "N/A"
            }
        }
    except Exception as e:
        logger.error(f"Unexpected error fetching agents from registry: {str(e)}")
        # Fall back to default status if there's an unexpected error
        agent_status = {
            "IT Lead": {
                "name": "IT Lead",
                "status": "online",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["assign_task", "review_code", "generate_project_plan"],
                "uptime": "N/A",
                "version": "N/A",
                "url": f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp"
            },
            "Requirements Engineer": {
                "name": "Requirements Engineer",
                "status": "offline",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["analyze_requirements", "validate_requirements"],
                "uptime": "N/A",
                "version": "N/A",
                "url": "N/A"
            },
            "Implementation Engineer": {
                "name": "Implementation Engineer",
                "status": "offline",
                "last_seen": datetime.utcnow().isoformat(),
                "capabilities": ["implement_feature", "generate_code"],
                "uptime": "N/A",
                "version": "N/A",
                "url": "N/A"
            }
        }

async def broadcast_message(message: dict):
    """Broadcast message to all active WebSocket connections"""
    for connection in active_connections[:]:  # Copy list to prevent modification during iteration
        try:
            await connection.send_text(json.dumps(message))
        except WebSocketDisconnect:
            active_connections.remove(connection)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Handle WebSocket connections for real-time updates"""
    await websocket.accept()
    active_connections.append(websocket)
    try:
        while True:
            # Listen for messages from client
            data = await websocket.receive_text()
            message = json.loads(data)
            
            # Process different types of messages
            if message.get("type") == "get_agents":
                # Refresh agent status from IT Lead server
                await refresh_agent_status_from_it_lead()
                await websocket.send_text(json.dumps({"type": "agent_list", "data": list(agent_status.values())}))
            elif message.get("type") == "get_agent_detail":
                agent_name = message.get("agent_name")
                if agent_name in agent_status:
                    await websocket.send_text(json.dumps({
                        "type": "agent_detail", 
                        "data": agent_status[agent_name]
                    }))
            elif message.get("type") == "refresh_agent_status":
                await refresh_agent_status_from_it_lead()
                agent_name = message.get("agent_name")
                if agent_name and agent_name in agent_status:
                    await websocket.send_text(json.dumps({
                        "type": "agent_detail", 
                        "data": agent_status[agent_name]
                    }))
                else:
                    await websocket.send_text(json.dumps({"type": "agent_list", "data": list(agent_status.values())}))
            elif message.get("type") == "assign_task":
                task_data = message.get("task_data")
                # Process task assignment via IT Lead
                await handle_task_assignment_via_it_lead(task_data)
                # Broadcast update to all clients
                await broadcast_message({
                    "type": "task_assigned",
                    "data": task_data
                })
            elif message.get("type") == "request_human_approval":
                approval_data = message.get("approval_data")
                # Process approval request via IT Lead
                await handle_approval_request_via_it_lead(approval_data)
                # Broadcast update to all clients
                await broadcast_message({
                    "type": "approval_requested",
                    "data": approval_data
                })
            elif message.get("type") == "submit_requirement_input":
                requirement_data = message.get("requirement_data")
                # Process requirement submission via IT Lead
                await handle_requirement_submission_via_it_lead(requirement_data)
                # Broadcast update to all clients
                await broadcast_message({
                    "type": "requirement_submitted",
                    "data": requirement_data
                })
            elif message.get("type") == "provide_feedback":
                feedback_data = message.get("feedback_data")
                # Process feedback via IT Lead
                await handle_feedback_via_it_lead(feedback_data)
                # Broadcast update to all clients
                await broadcast_message({
                    "type": "feedback_provided",
                    "data": feedback_data
                })
            else:
                # Echo back unknown message types
                await websocket.send_text(json.dumps({"type": "error", "message": "Unknown message type"}))
    except WebSocketDisconnect:
        active_connections.remove(websocket)
        logger.info(f"WebSocket disconnected")

async def handle_task_assignment_via_it_lead(task_data: dict):
    """Handle enhanced task assignment by calling IT Lead server with full context"""
    logger.info(f"Assigning task via IT Lead: {task_data}")
    logger.info(f"Task context: {task_data.get('context', {})}")

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:  # Increased timeout for complex tasks
            # Build comprehensive arguments including all metadata and context
            base_arguments = {
                "task_id": task_data.get("id", task_data.get("task_id")),
                "task_description": task_data.get("description"),
                "assignee": task_data.get("assignee"),  # IT Lead will intelligently route based on content analysis
                "priority": task_data.get("priority", "medium")
            }

            # Add optional fields if present
            if task_data.get("dueDate"):
                base_arguments["deadline"] = task_data.get("dueDate")

            # Include full context metadata for intelligent routing
            context = task_data.get("context", {})
            logger.info(f"Context received: {context}")
            if context:
                base_arguments["metadata"] = {
                    "tags": context.get("tags", []),
                    "code_diff": context.get("code_diff"),
                    "programming_language": context.get("programming_language"),
                    "framework": context.get("framework"),
                    "acceptance_criteria": context.get("acceptance_criteria"),
                    "business_context": context.get("business_context"),
                    "deploy_after_implementation": context.get("deploy_after_implementation", False),
                    "requires_client": context.get("requires_client", False),
                    "spec_first": context.get("spec_first", False),
                    "visual_assets": context.get("visual_assets") or None,
                    "depends_on": [str(x).strip() for x in
                                   (context.get("depends_on") or [])
                                   if str(x).strip()],
                    "product_id": context.get("product_id"),
                    # artifact_kind=binary: the deliverable is a built file
                    # (APK/CLI/image), not a web app - gates branch on it
                    "artifact_kind": context.get("artifact_kind") or None,
                    "artifact_subtype": context.get("artifact_subtype") or None,
                }
                logger.info(f"Built metadata with deploy_after_implementation={base_arguments['metadata'].get('deploy_after_implementation')}")

            # Add dependencies if present
            if task_data.get("dependencies"):
                base_arguments["metadata"]["dependencies"] = task_data.get("dependencies")

            logger.info(f"Sending to IT Lead: base_arguments={base_arguments}")

            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": task_data.get("id", task_data.get("task_id")),
                    "method": "tools/call",
                    "params": {
                        "name": "assign_task",  # Submit to IT Lead for intelligent routing
                        "arguments": base_arguments
                    }
                }
            )

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Task successfully submitted to IT Lead: {task_data.get('id')}")
                
                # Log assignment details from the response
                if "result" in result and isinstance(result["result"], dict):
                    assign_result = result["result"]
                    logger.info(f"Assignment status: {assign_result.get('status', 'unknown')}")
                    logger.info(f"Assigned to: {assign_result.get('assigned_to', 'unassigned')}")
                    
                    # Log routing decision details
                    if "metadata" in assign_result:
                        metadata = assign_result["metadata"]
                        if isinstance(metadata, dict):
                            llm_plan = metadata.get("llm_plan")
                            if llm_plan and isinstance(llm_plan, dict):
                                logger.info(f"LLM Plan: primary_agent={llm_plan.get('primary_agent')}, tools={list(llm_plan.get('tools', {}).keys())}")
                            
                            routing_decision = metadata.get("routing_decision")
                            if routing_decision and isinstance(routing_decision, dict):
                                confidence = routing_decision.get("confidence", 0)
                                logger.info(f"Routing confidence: {confidence:.2f}")

                return {"success": True, "result": result}
            else:
                error_msg = f"Failed to submit task to IT Lead: {response.status_code}"
                if response.text:
                    error_msg += f" - {response.text[:500]}"
                logger.error(error_msg)
                return {"success": False, "error": error_msg}

    except httpx.RequestError as e:
        error_msg = f"Error sending task to IT Lead: {str(e)}"
        logger.error(error_msg)
        return {"success": False, "error": error_msg}

async def handle_approval_request_via_it_lead(approval_data: dict):
    """Handle approval request by calling IT Lead server"""
    logger.info(f"Handling approval request via IT Lead: {approval_data}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Call the request_human_approval tool on the IT Lead server
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "approval_request",
                    "method": "tools/call",
                    "params": {
                        "name": "request_human_approval",
                        "arguments": approval_data
                    }
                }
            )
            
            if response.status_code == 200:
                logger.info("Approval request sent successfully via IT Lead")
            else:
                logger.error(f"Failed to send approval request via IT Lead: {response.status_code}")
                
    except httpx.RequestError as e:
        logger.error(f"Error sending approval request to IT Lead: {str(e)}")

async def handle_requirement_submission_via_it_lead(requirement_data: dict):
    """Handle requirement submission by calling IT Lead server"""
    logger.info(f"Handling requirement submission via IT Lead: {requirement_data}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Call the submit_requirement_input tool on the IT Lead server
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "requirement_submit",
                    "method": "tools/call",
                    "params": {
                        "name": "submit_requirement_input",
                        "arguments": requirement_data
                    }
                }
            )
            
            if response.status_code == 200:
                logger.info("Requirement submitted successfully via IT Lead")
            else:
                logger.error(f"Failed to submit requirement via IT Lead: {response.status_code}")
                
    except httpx.RequestError as e:
        logger.error(f"Error submitting requirement to IT Lead: {str(e)}")

async def handle_feedback_via_it_lead(feedback_data: dict):
    """Handle feedback by calling IT Lead server"""
    logger.info(f"Handling feedback via IT Lead: {feedback_data}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Call the provide_feedback tool on the IT Lead server
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "feedback_submit",
                    "method": "tools/call",
                    "params": {
                        "name": "provide_feedback",
                        "arguments": feedback_data
                    }
                }
            )
            
            if response.status_code == 200:
                logger.info("Feedback submitted successfully via IT Lead")
            else:
                logger.error(f"Failed to submit feedback via IT Lead: {response.status_code}")
                
    except httpx.RequestError as e:
        logger.error(f"Error submitting feedback to IT Lead: {str(e)}")

@app.get("/")
async def root():
    """Root endpoint for health check"""
    return {"message": "MCP Agent Web UI Backend is running", "status": "healthy"}

@app.get("/api/agents")
async def get_agents():
    """Get list of all agents and their status from IT Lead server"""
    # Refresh status from IT Lead server before returning
    await refresh_agent_status_from_it_lead()
    return list(agent_status.values())

@app.get("/api/agents/{agent_name}")
async def get_agent_detail(agent_name: str):
    """Get detailed information about a specific agent from IT Lead server"""
    # Refresh status from IT Lead server
    await refresh_agent_status_from_it_lead()
    
    if agent_name not in agent_status:
        raise HTTPException(status_code=404, detail="Agent not found")
    
    return agent_status[agent_name]

@app.post("/api/agents/{agent_name}/refresh")
async def refresh_agent(agent_name: str):
    """Manually refresh the status of a specific agent from IT Lead server"""
    # Refresh status from IT Lead server
    await refresh_agent_status_from_it_lead()
    
    if agent_name not in agent_status:
        raise HTTPException(status_code=404, detail="Agent not found")
    
    return {"message": f"Refreshed status for {agent_name}", "data": agent_status[agent_name]}

@app.post("/api/tasks/assign")
async def assign_task_endpoint(task: TaskAssignment):
    """Endpoint to assign a task via IT Lead server"""
    logger.info(f"Task assigned via IT Lead: {task.title} to {task.assignee}")
    
    # Validate that the assignee is a known agent role (case-insensitive for IT Lead)
    await refresh_agent_status_from_it_lead()
    
    # Normalize assignee for comparison (IT Lead variations)
    normalized_assignee = task.assignee.lower()
    valid_assignees = {k.lower(): k for k in agent_status.keys()}
    
    if normalized_assignee not in valid_assignees:
        raise HTTPException(status_code=400, detail=f"Unknown agent: {task.assignee}")
    
    # Use canonical name for agent_status lookup
    canonical_assignee = valid_assignees[normalized_assignee]
    if task.assignee != canonical_assignee:
        logger.info(f"Normalized assignee '{task.assignee}' to '{canonical_assignee}'")
        task.assignee = canonical_assignee
    
    # Simulate task assignment
    task_dict = task.dict()
    task_dict["status"] = "assigned"
    # "metadata" is an accepted alias for "context" (see model note): without
    # it product_id was dropped and product tasks silently ran greenfield.
    if task.metadata:
        merged = dict(task.metadata)
        merged.update(task.context or {})
        task_dict["context"] = merged
    
    # Send the task assignment to IT Lead server
    outcome = await handle_task_assignment_via_it_lead(task_dict)
    # Surface IT Lead's concurrency-guard rejection instead of claiming success
    inner = ((outcome or {}).get("result") or {})
    inner = inner.get("result", inner) if isinstance(inner, dict) else {}
    if isinstance(inner, dict) and (inner.get("rejected") or inner.get("error")):
        raise HTTPException(status_code=409,
                            detail=str(inner.get("error") or "assignment rejected"))
    
    # Broadcast the task assignment to all connected clients
    await broadcast_message({
        "type": "task_assigned",
        "data": task_dict
    })
    
    return {"message": "Task assigned successfully", "task_id": task.task_id}

@app.post("/api/approvals/request")
async def request_approval_endpoint(approval: ApprovalRequest):
    """Endpoint to request human approval via IT Lead server"""
    logger.info(f"Requesting approval via IT Lead: {approval.request_title}")
    
    # Send the approval request to IT Lead server
    await handle_approval_request_via_it_lead(approval.dict())
    
    # Broadcast the approval request to all connected clients
    await broadcast_message({
        "type": "approval_requested",
        "data": approval.dict()
    })
    
    return {"message": "Approval request submitted successfully", "request_id": f"approval-{hash(str(approval.dict())) % 10000}"}

@app.post("/api/requirements/submit")
async def submit_requirement_endpoint(requirement: RequirementInput):
    """Endpoint to submit requirements via IT Lead server"""
    logger.info(f"Submitting requirement via IT Lead: {requirement.requirement_text[:50]}...")
    
    # Send the requirement to IT Lead server
    await handle_requirement_submission_via_it_lead(requirement.dict())

    step_result = None
    if requirement.task_id:
        # P10 п.7: manual step A on an existing task (same code path).
        step_result = await _it_lead_tool("run_requirements_step",
                                          {"task_id": requirement.task_id})
    
    # Broadcast the requirement submission to all connected clients
    await broadcast_message({
        "type": "requirement_submitted",
        "data": requirement.dict()
    })
    
    return {"message": "Requirement submitted successfully",
            "requirement_id": f"req-{hash(str(requirement.dict())) % 10000}",
            **({"requirements_step": step_result} if step_result is not None else {})}

@app.post("/api/feedback/provide")
async def provide_feedback_endpoint(feedback: Feedback):
    """Endpoint to provide feedback via IT Lead server"""
    logger.info(f"Providing feedback via IT Lead on {feedback.feedback_target}")

    # Send the feedback to IT Lead server
    await handle_feedback_via_it_lead(feedback.dict())

    # Broadcast the feedback to all connected clients
    await broadcast_message({
        "type": "feedback_provided",
        "data": feedback.dict()
    })

    return {"message": "Feedback provided successfully", "feedback_id": f"feedback-{hash(str(feedback.dict())) % 10000}"}


@app.post("/api/tasks/{task_id}/request-rework")
async def request_rework_endpoint(task_id: str, rework_request: ReworkRequest):
    """Endpoint to request task rework via IT Lead server"""
    logger.info(f"Requesting rework for task {task_id}: {rework_request.issue_description[:50]}...")

    # Validate priority
    if rework_request.priority not in ["low", "medium", "high", "critical"]:
        raise HTTPException(status_code=400, detail="Invalid priority. Must be: low, medium, high, critical")

    # Use task_id from URL (more reliable), override any in body
    # Build the rework arguments
    rework_args = {
        "task_id": task_id,  # Use URL parameter
        "issue_description": rework_request.issue_description,
        "additional_comments": rework_request.additional_comments,
        "priority": rework_request.priority
    }

    # Call the request_task_rework tool on IT Lead server
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"rework-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "request_task_rework",
                        "arguments": rework_args
                    }
                }
            )

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Rework request submitted successfully for task {task_id}")
                return {"success": True, "message": f"Rework requested for task {task_id}", "result": result}
            else:
                logger.error(f"Failed to submit rework request: {response.status_code}")
                raise HTTPException(status_code=500, detail=f"Failed to submit rework request: {response.text[:200]}")
    except httpx.RequestError as e:
        logger.error(f"Error submitting rework request to IT Lead: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead: {str(e)}")


class ClarificationAnswer(BaseModel):
    answers: dict  # {FIELD: answer text}
    answered_by: str = "human_operator"
    env_fields: list = []     # answered fields to inject into container env
    secret_fields: list = []  # answered fields that are secrets (env-only)


async def _it_lead_tool(name: str, arguments: dict):
    """Call an IT Lead MCP tool and unwrap the jsonrpc envelope."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
            json={"jsonrpc": "2.0", "id": f"clar-{name}", "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}})
    if response.status_code != 200:
        raise HTTPException(status_code=502,
                            detail=f"IT Lead error {response.status_code}: {response.text[:200]}")
    payload = response.json()
    # JSON-RPC error envelope must not be silently unwrapped to {}
    if isinstance(payload, dict) and payload.get("error"):
        err = payload["error"]
        raise HTTPException(status_code=409,
                            detail=str(err.get("message", err))[:300])
    return payload.get("result", {}) or {}


@app.get("/api/clarifications/pending")
async def get_pending_clarifications():
    """Questions the pipeline is waiting answers for (requestor bell)."""
    return await _it_lead_tool("get_pending_clarifications", {})


@app.post("/api/tasks/{task_id}/env_proposal")
async def answer_env_proposal(task_id: str, body: dict = None):
    """Decision on an env_proposal bell page: 'применить всё' writes the
    PRODUCT_<NAME>_ENV_* lines into the host .env (idempotent, backup),
    'применить, но VAR=другое' overrides one value, 'отклонить' closes it."""
    b = body or {}
    return await _it_lead_tool("answer_env_proposal",
                               {"task_id": task_id, "id": b.get("id", ""),
                                "answer": b.get("answer", "")})


_llm_status_cache = {"ts": 0.0, "data": None}


def _platform_pg():
    import os as _os
    import psycopg2
    return psycopg2.connect(host=_os.environ.get("POSTGRES_HOST", "127.0.0.1"),
                            port=int(_os.environ.get("POSTGRES_PORT", "5432")),
                            dbname=_os.environ.get("POSTGRES_DB", "mcp_registry"),
                            user=_os.environ.get("POSTGRES_USER", "postgres"),
                            password=_os.environ.get("POSTGRES_PASSWORD", "postgres"))


@app.get("/api/platform/status")
async def platform_status():
    """P7/P5: platform-level flags (gates_degraded, registry_degraded,
    reader_dead, platform_alert) — the banner read-path."""
    import json as _json
    try:
        c = _platform_pg()
        with c.cursor() as cur:
            cur.execute("SELECT key, value, updated_at FROM platform_state")
            out = {k: {"value": (_json.loads(v) if isinstance(v, str) else v),
                       "updated_at": str(ts)} for k, v, ts in cur.fetchall()}
        c.close()
        return {"ok": not any(k in out for k in
                ("gates_degraded", "registry_degraded", "reader_dead", "platform_alert")),
                "flags": out}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"platform_state unreadable: {e}")


@app.post("/api/tasks/{task_id}/escalate")
async def escalate_deployment(task_id: str, payload: dict,
                              x_platform_escalate: str | None = Header(None)):
    """P6: warden escalation endpoint (role platform_escalate via token).
    Escalation #1: activity only, status untouched. Escalation #2 (cap,
    pattern «2 kills -> give_up»): give_up event + failed + docker stop of
    the deployment containers + row deactivation (no port leaks, warden
    stops seeing the row via WHERE active)."""
    import json as _json
    import os as _os
    import subprocess as _sp
    secret = _os.environ.get("PLATFORM_ESCALATE_TOKEN", "")
    if not secret or x_platform_escalate != secret:
        raise HTTPException(status_code=403, detail="platform_escalate token required")
    reason = str((payload or {}).get("reason") or "unhealthy")[:200]
    c = _platform_pg()
    with c.cursor() as cur:
        cur.execute("SELECT metadata, status FROM task_registry WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row:
            c.close()
            raise HTTPException(status_code=404, detail=f"task {task_id} not found")
        md = row[0] if isinstance(row[0], dict) else (__import__("json").loads(row[0] or "{}"))
        count = int(md.get("warden_escalations") or 0) + 1
        ts = __import__("time").time()
        ev = _json.dumps([{"ts": ts, "event": "escalate", "agent": "deployment-warden",
                           "detail": f"#{count}: {reason}"}])
        cur.execute("UPDATE task_registry SET metadata = COALESCE(metadata,'{}'::jsonb) || %s::jsonb WHERE task_id=%s",
                    (_json.dumps({"warden_escalations": count}), task_id))
        cur.execute("UPDATE task_registry SET activity = COALESCE(activity,'[]'::jsonb) || %s::jsonb WHERE task_id=%s",
                    (ev, task_id))
        gave_up = count >= 2
        if gave_up:
            cur.execute("UPDATE task_registry SET status='failed', status_reason=%s, "
                        "status_history = COALESCE(status_history,'[]'::jsonb) || %s::jsonb WHERE task_id=%s",
                        (f"give_up: деплой нездоров после 2 эскалаций ({reason})",
                         _json.dumps([{"status": "failed", "timestamp": ts,
                                        "reason": "warden give_up"}]), task_id))
            cur.execute("UPDATE task_registry SET activity = COALESCE(activity,'[]'::jsonb) || %s::jsonb WHERE task_id=%s",
                        (_json.dumps([{"ts": ts, "event": "watchdog_gave_up", "agent": "deployment-warden",
                                        "detail": f"2 эскалации, причина: {reason}"}]), task_id))
            cur.execute("SELECT container_id FROM task_deployments WHERE task_id=%s AND active", (task_id,))
            containers = [r[0] for r in cur.fetchall() if r[0]]
            cur.execute("UPDATE task_deployments SET active=FALSE, ended_at=now() WHERE task_id=%s AND active", (task_id,))
        else:
            containers = []
    c.commit()
    c.close()
    stopped = []
    for cid in containers:
        try:
            _sp.run(["docker", "stop", cid], capture_output=True, timeout=60)
            stopped.append(cid)
        except Exception:
            pass
    import sys as _sys
    _sys.stderr.write(f"escalate {task_id} #{count} gave_up={gave_up} stopped={stopped}\n")
    return {"escalation": count, "gave_up": gave_up, "stopped": stopped}


@app.post("/api/platform/status/unstick")
async def platform_unstick(x_platform_operator: str | None = Header(None)):
    """P5/Q6: manual unstick — role platform_operator via token (NOT any
    local process). Clears platform_alert always and gates_degraded on
    explicit request; every use is journald-logged."""
    import os as _os
    import sys as _sys
    secret = _os.environ.get("PLATFORM_OPERATOR_TOKEN", "")
    if not secret or x_platform_operator != secret:
        raise HTTPException(status_code=403, detail="platform_operator token required")
    import json as _json
    c = _platform_pg()
    cleared = []
    with c.cursor() as cur:
        for key in ("platform_alert", "gates_degraded"):
            cur.execute("DELETE FROM platform_state WHERE key=%s RETURNING key", (key,))
            cleared += [r[0] for r in cur.fetchall()]
        cur.execute(
            "INSERT INTO platform_state(key, value) VALUES ('last_unstick', %s) "
            "ON CONFLICT(key) DO UPDATE SET value=%s, updated_at=now()",
            (_json.dumps({"cleared": cleared, "ts": __import__("time").time()}),) * 2)
    c.commit()
    c.close()
    _sys.stderr.write(f"platform_unstick by platform_operator cleared={cleared}\n")
    return {"cleared": cleared}


@app.get("/api/llm-status")
async def llm_status():
    """Inference-server status proxy with a server-side cache (TTL
    LLM_STATUS_TTL, default 15s): one upstream fetch per TTL for ALL clients,
    so the dashboard never loads the batch GPU. Never hardcodes the URL:
    derived from LLM_PROVIDER_URL; without it -> {configured: false}."""
    import time as _t
    from urllib.parse import urlparse
    ttl = int(os.environ.get("LLM_STATUS_TTL", "15"))
    now = _t.time()
    if _llm_status_cache["data"] is not None and now - _llm_status_cache["ts"] < ttl:
        return {**_llm_status_cache["data"], "stale": False,
                "age_s": round(now - _llm_status_cache["ts"], 1)}
    base = getattr(settings, "LLM_PROVIDER_URL", "") or os.environ.get("LLM_PROVIDER_URL", "")
    u = urlparse(base)
    if "://" not in base or not u.netloc:
        return {"configured": False}
    root = f"{u.scheme}://{u.netloc}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            try:
                h = (await c.get(root + "/health")).json()
            except Exception:
                h = {}
            try:
                ca = (await c.get(root + "/cache")).json()
            except Exception:
                ca = {}
        data = {"configured": True,
                "health": {k: h.get(k) for k in ("busy", "busy_for_s", "in_flight",
                           "queued", "slots", "slot_ctx", "capability_probe",
                           "model", "max_tokens_cap")},
                "cache": {k: ca.get(k) for k in ("hit_rate", "token_hit_rate",
                          "waiting_for_room", "stale_s", "pool")}}
        _llm_status_cache.update(ts=now, data=data)
        return {**data, "stale": False, "age_s": 0}
    except Exception as e:
        if _llm_status_cache["data"] is not None:
            return {**_llm_status_cache["data"], "stale": True,
                    "age_s": round(now - _llm_status_cache["ts"], 1)}
        return {"configured": False, "error": str(e)[:120]}


@app.get("/api/retro/latest")
async def get_retro_latest():
    """Latest nightly retro digest (team health snapshot)."""
    return await _it_lead_tool("get_retro_digest", {})


@app.get("/api/retro/proposals")
async def get_retro_proposals():
    """Improvement proposals awaiting approval + recent history."""
    return await _it_lead_tool("get_retro_proposals", {})


@app.post("/api/retro/proposals/{pid}/approve")
async def approve_retro_proposal(pid: int):
    return await _it_lead_tool("approve_retro_proposal", {"id": pid})


@app.post("/api/retro/proposals/{pid}/reject")
async def reject_retro_proposal(pid: int, body: dict = None):
    return await _it_lead_tool("reject_retro_proposal",
                               {"id": pid, "reason": (body or {}).get("reason", "")})


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task_endpoint(task_id: str):
    """Stop an active task: marks it cancelled and aborts the coder session."""
    logger.info(f"Cancelling task {task_id}")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={"jsonrpc": "2.0", "id": f"cancel-{task_id}",
                      "method": "tools/call",
                      "params": {"name": "cancel_task",
                                 "arguments": {"task_id": task_id}}})
            if response.status_code == 200:
                res = response.json().get("result", {})
                if isinstance(res, dict) and not res.get("success"):
                    raise HTTPException(status_code=409,
                                        detail=str(res.get("error", "cancel rejected"))[:300])
                return {"success": True, "result": res}
            raise HTTPException(status_code=500,
                                detail=f"IT Lead returned {response.status_code}: {response.text[:200]}")
    except httpx.RequestError as e:
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead: {str(e)}")


@app.post("/api/tasks/{task_id}/restart")
async def restart_task_endpoint(task_id: str, body: dict = None):
    """Restart a failed/stale task from a step: from_step = auto|build|gates|deploy."""
    from_step = (body or {}).get("from_step", "auto")
    # B4: finalize (resume at finalization only) is executed on the IT Lead
    # side (restart_task supports it, incl. auto-fallback when the workspace
    # is gone); the BE must not block it at the door.
    if from_step not in ("auto", "build", "gates", "deploy", "finalize"):
        raise HTTPException(status_code=400,
                            detail="from_step must be auto/build/gates/deploy/finalize")
    logger.info(f"Restarting task {task_id} from {from_step}")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"restart-{task_id}",
                    "method": "tools/call",
                    "params": {"name": "restart_task",
                               "arguments": {"task_id": task_id, "from_step": from_step}}
                }
            )
            if response.status_code == 200:
                res = response.json().get("result", {})
                if isinstance(res, dict) and not res.get("success"):
                    raise HTTPException(status_code=409,
                                        detail=str(res.get("error", "restart rejected"))[:300])
                return {"success": True, "result": res}
            raise HTTPException(status_code=500,
                                detail=f"IT Lead returned {response.status_code}: {response.text[:200]}")
    except httpx.RequestError as e:
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead: {str(e)}")


@app.post("/api/tasks/{task_id}/archive")
async def archive_task_endpoint(task_id: str, body: dict = None):
    return await _it_lead_tool("archive_task", {
        "task_id": task_id, "archived": (body or {}).get("archived", True)})


@app.post("/api/tasks/{task_id}/delete")
async def delete_task_endpoint(task_id: str, body: dict = None):
    res = await _it_lead_tool("delete_task", {
        "task_id": task_id, "confirm": (body or {}).get("confirm", "")})
    # attachments live on this host: purge them with the task
    try:
        import shutil
        shutil.rmtree(_task_files_dir(task_id), ignore_errors=True)
    except Exception:
        pass
    # published binary artifacts too (ARTIFACTS_DIR/<task>, like task-files);
    # IT-Lead's delete_task purges the same dir - double rmtree is a no-op
    try:
        import shutil
        _adir = os.path.realpath(ARTIFACTS_DIR)
        _tgt = os.path.realpath(os.path.join(_adir, task_id))
        if _tgt.startswith(_adir + os.sep) and _tgt != _adir:
            shutil.rmtree(_tgt, ignore_errors=True)
    except Exception:
        pass
    return res


# ---------------------------------------------------------------------------
# Native task attachments: photos and other files the requestor ships WITH
# the task. Stored under data/task-files/<task_id>/ on this host; the build
# pipeline copies them into the coder workspace as input/ (see it-lead
# _build_via_opencode -> coder build_project attachments_dir).
# ---------------------------------------------------------------------------
def _task_files_dir(task_id: str) -> str:
    if not task_id or ".." in task_id or any(c in task_id for c in "/\\\x00"):
        raise HTTPException(400, "некорректный task_id")
    return os.path.join(TASK_FILES_DIR, task_id)


@app.post("/api/tasks/{task_id}/attachments")
async def upload_task_attachment(task_id: str, file: UploadFile = File(...)):
    import shutil
    d = _task_files_dir(task_id)
    os.makedirs(d, exist_ok=True)
    name = os.path.basename(file.filename or "").strip().replace("\x00", "")
    root, ext = os.path.splitext(name)
    ext = ext.lower().lstrip(".")
    if not name or not root:
        raise HTTPException(400, "пустое имя файла")
    if ext not in IMG_EXTS:
        raise HTTPException(400, f"разрешены только изображения: {', '.join(sorted(IMG_EXTS))}")
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(413, "файл больше 20 МБ")
    total = sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d))
    if total + len(data) > 500 * 1024 * 1024:
        raise HTTPException(413, "лимит 500 МБ на задачу")
    safe = f"{len(os.listdir(d)) + 1:02d}-{name}"
    with open(os.path.join(d, safe), "wb") as f:
        f.write(data)
    # refresh the sample passport right here: every later stage (planner,
    # requirements engineer, spec writer, QA) must see the same factual
    # picture of the data from the first second of the task's life
    passport_md = ""
    try:
        sys.path.insert(0, os.path.join(_BASE_DIR, "it-lead-mcp-server"))
        from it_lead_mcp_server.utils import sample_passport
        _pp, passport_md = sample_passport.write_passport(d)
    except Exception as e:
        logger.warning(f"sample passport failed: {e}")
    return {"success": True, "name": safe, "size": len(data),
            "passport": passport_md}


@app.get("/api/tasks/{task_id}/attachments")
async def list_task_attachments(task_id: str):
    d = _task_files_dir(task_id)
    if not os.path.isdir(d):
        return {"success": True, "files": []}
    return {"success": True, "files": [
        {"name": fn, "size": os.path.getsize(os.path.join(d, fn))}
        for fn in sorted(os.listdir(d))]}


@app.get("/api/tasks/{task_id}/attachments/{name}")
async def get_task_attachment(task_id: str, name: str):
    d = _task_files_dir(task_id)
    fp = os.path.realpath(os.path.join(d, os.path.basename(name)))
    if not fp.startswith(os.path.realpath(d) + os.sep) or not os.path.isfile(fp):
        raise HTTPException(404, "файл не найден")
    return FileResponse(fp, filename=os.path.basename(name))


@app.get("/api/products")
async def list_products():
    return await _it_lead_tool("list_products", {})


@app.post("/api/products")
async def import_product(body: dict):
    return await _it_lead_tool("import_product", {
        "name": body.get("name", ""), "description": body.get("description", ""),
        "source_url": body.get("source_url", ""),
        "seed_task_id": body.get("seed_task_id", ""),
        "readonly": bool(body.get("readonly"))})


@app.post("/api/products/{pid}/publish")
async def publish_product(pid: int, body: dict = None):
    b = body or {}
    return await _it_lead_tool("publish_product", {
        "id": pid, "github_repo": b.get("github_repo", ""),
        "private": b.get("private", True), "confirm": b.get("confirm", ""),
        "force": b.get("force", False)})


@app.get("/api/products/{pid}/upstream")
async def check_upstream(pid: int):
    return await _it_lead_tool("check_upstream", {"id": pid})


@app.get("/api/products/{pid}/files")
async def product_files(pid: int):
    return await _it_lead_tool("list_product_files", {"id": pid})


@app.get("/api/products/{pid}/file/{path:path}")
async def product_file(pid: int, path: str):
    return await _it_lead_tool("get_product_file", {"id": pid, "path": path})


@app.post("/api/products/{pid}/upstream/pull")
async def pull_upstream(pid: int, body: dict = None):
    b = body or {}
    return await _it_lead_tool("pull_upstream", {
        "id": pid, "mode": b.get("mode", "ff"), "confirm": b.get("confirm", "")})


@app.post("/api/products/{pid}/upstream/rollback")
async def rollback_upstream(pid: int, body: dict = None):
    b = body or {}
    return await _it_lead_tool("rollback_upstream", {"id": pid, "tag": b.get("tag", "")})


@app.get("/api/products/{pid}/consistency")
async def product_consistency(pid: int):
    """mirror_url/work_url vs github_url: divergence = stale-tree PR risk."""
    return await _it_lead_tool("check_product_consistency", {"id": pid})


@app.get("/api/products/{pid}/env-status")
async def product_env_status(pid: int):
    """Expected PRODUCT_<NAME>_ENV_* vars and whether each is set.
    Presence only — values never leave the server."""
    return await _it_lead_tool("product_env_status", {"id": pid})


@app.post("/api/products/migrate")
async def migrate_products():
    """Explicit migration of .187-based products to github (never automatic).
    Report: [{id, name, action}] — action=needs_github_repo means the github
    repo does not exist yet and nothing was touched."""
    return await _it_lead_tool("migrate_products", {})


# --- product runtime registry (Deployments tab «Продукты» section) -----------

async def _adopt_existing_deployments():
    """Best-effort backfill: bind live deploy-task-* containers to products
    that have no runtime recorded. Never fails the caller (docker/IT Lead may
    be down; the tab still renders)."""
    try:
        return await _it_lead_tool("adopt_existing_deployments", {})
    except Exception as e:
        logger.info(f"adopt_existing_deployments skipped: {e}")
        return {"success": False}


@app.get("/api/products/runtimes")
async def list_product_runtimes():
    """Per product: name, status (running/exited/none), stable URL, port and
    the last deploying task (id + title). Backfills the registry first."""
    await _adopt_existing_deployments()
    try:
        return await _it_lead_tool("list_product_runtimes", {})
    except HTTPException:
        raise
    except Exception as e:
        logger.info(f"list_product_runtimes unavailable: {e}")
        return {"success": False, "runtimes": []}


@app.get("/api/products/{pid}/runtime")
async def get_product_runtime(pid: int):
    """{container, status (running/exited/none), url, port} of one product."""
    return await _it_lead_tool("get_product_runtime", {"id": pid})


@app.post("/api/products/{pid}/runtime/{action}")
async def control_product_runtime(pid: int, action: str, body: dict = None):
    """docker start/stop/restart of the product's container (IT Lead side).

    Body may carry {"force_new_port": true} - the «Переехать на свободный
    порт» button: the container is recreated on the nearest free port of
    PORT_POOL even when the saved one looks usable."""
    if action not in ("start", "stop", "restart"):
        raise HTTPException(status_code=400,
                            detail="действие должно быть start, stop или restart")
    force_new_port = bool((body or {}).get("force_new_port"))
    args = {"id": pid, "action": action}
    if force_new_port:
        args["force_new_port"] = True
    res = await _it_lead_tool("control_product_runtime", args)
    if isinstance(res, dict) and res.get("success") is False:
        raise HTTPException(status_code=502,
                            detail=res.get("error") or "docker-команда не выполнена")
    return res


@app.post("/api/products/{pid}/deploy")
async def deploy_product_endpoint(pid: int):
    """«Задеплоить»: creates (idempotently) a deploy task for a product that
    has code but no container. IT Lead validates (repo has commits, no running
    container, no unfinished deploy task already) and creates the task through
    the same assign mechanism as POST /api/tasks/assign."""
    res = await _it_lead_tool("deploy_product", {"id": pid})
    if isinstance(res, dict) and res.get("success") is False:
        try:
            code = int(res.get("code"))
        except (TypeError, ValueError):
            code = 502
        if code not in (400, 404, 409, 502):
            code = 502
        raise HTTPException(status_code=code,
                            detail=str(res.get("error") or "задача-деплой не создана"))
    if not isinstance(res, dict) or not res.get("task_id"):
        raise HTTPException(status_code=502, detail="IT Lead не вернул task_id")
    return {"task_id": res["task_id"], "status": res.get("status", "queued")}


@app.get("/api/pipeline/alerts")
async def get_pipeline_alerts():
    """Recent pipeline incidents: rework rejections, self-fix failures, timeouts."""
    return await _it_lead_tool("get_pipeline_alerts", {})


@app.get("/api/selffix")
async def get_selffix_queue():
    """Self-fix items: diffs awaiting review plus recent history."""
    return await _it_lead_tool("get_selffix_queue", {})


@app.post("/api/selffix")
async def file_self_fix(body: dict):
    """File a complaint about the platform itself; team fixes a snapshot."""
    return await _it_lead_tool("request_self_fix", {
        "complaint": body.get("complaint", ""),
        "area": body.get("area", "web-ui-frontend")})


@app.get("/api/selffix/{sid}/diff")
async def get_selffix_diff(sid: int):
    return await _it_lead_tool("get_selffix_diff", {"id": sid})


@app.post("/api/selffix/{sid}/approve")
async def approve_selffix(sid: int):
    return await _it_lead_tool("approve_selffix", {"id": sid})


@app.post("/api/selffix/{sid}/reject")
async def reject_selffix(sid: int, body: dict = None):
    return await _it_lead_tool("reject_selffix",
                               {"id": sid, "reason": (body or {}).get("reason", "")})


@app.post("/api/tasks/{task_id}/clarify")
async def answer_clarification_endpoint(task_id: str, body: ClarificationAnswer):
    """Deliver the requestor's answers; the paused pipeline resumes planning."""
    result = await _it_lead_tool("answer_clarification", {
        "task_id": task_id, "answers": body.answers, "answered_by": body.answered_by,
        "env_fields": body.env_fields, "secret_fields": body.secret_fields})
    if isinstance(result, dict) and not result.get("success", True):
        # terminal task (cancelled/failed/done) -> conflict, not a bad request:
        # an old form must be rejected loudly, never resurrect the planner
        code = 409 if result.get("terminal") else 400
        raise HTTPException(status_code=code, detail=str(result.get("error", "rejected")))
    return result

@app.post("/api/tasks/update")
async def update_task_status_endpoint(update: TaskStatusUpdate):
    """Update the status of a task"""
    logger.info(f"Task status updated: {update.task_id} - {update.status}")
    
    # Broadcast the task update to all connected clients
    await broadcast_message({
        "type": "task_updated",
        "data": update.dict()
    })

@app.post("/api/tasks/delete")
async def delete_task_endpoint(task_data: dict):
    """Delete a task from IT Lead server"""
    task_id = task_data.get("task_id")
    if not task_id:
        raise HTTPException(status_code=400, detail="task_id is required")
    
    logger.info(f"Deleting task: {task_id}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"delete-task-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "delete_task",
                        "arguments": {"task_id": task_id}
                    }
                }
            )
            
            if response.status_code == 200:
                result = response.json()
                logger.info(f"Task deleted: {result}")
                # published binary artifacts live on this host: purge the
                # task's ARTIFACTS_DIR slice with it (like task-files above)
                try:
                    import shutil
                    _adir = os.path.realpath(ARTIFACTS_DIR)
                    _tgt = os.path.realpath(os.path.join(_adir, str(task_id)))
                    if _tgt.startswith(_adir + os.sep) and _tgt != _adir:
                        shutil.rmtree(_tgt, ignore_errors=True)
                except Exception:
                    pass
                return {"message": f"Task {task_id} has been deleted", "success": True}
            else:
                logger.error(f"Failed to delete task: {response.status_code}")
                raise HTTPException(status_code=500, detail=f"Failed to delete task")
    except Exception as e:
        logger.error(f"Error deleting task: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

    
    return {"message": "Task status updated successfully", "task_id": update.task_id}

def _extract_creation_params(task: dict) -> dict:
    """Normalize what the requestor chose at creation time (product, deploy,
    framework, ...) so the UI can show it after the fact. The form values are
    stored under metadata.original_arguments[.original_arguments].metadata."""
    md = task.get("metadata") or {}
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except Exception:
            md = {}
    src = md
    node = md
    for _ in range(3):  # assign_task -> async wrapper nests original_arguments deeper
        node = (node.get("original_arguments") or {}) if isinstance(node, dict) else {}
        if isinstance(node, dict) and isinstance(node.get("metadata"), dict):
            src = node["metadata"]
    def g(key):
        for d in (src, md):
            if isinstance(d, dict) and d.get(key) not in (None, "", [], {}):
                return d[key]
        return None
    return {
        "product_id": g("product_id"),
        "deploy": g("deploy_after_implementation"),
        "framework": g("framework"),
        "language": g("programming_language"),
        "requires_client": g("requires_client"),
        "visual_assets": g("visual_assets"),
        "depends_on": g("depends_on"),
        "acceptance": g("acceptance_criteria"),
        "business_context": g("business_context"),
    }


async def fetch_tasks_from_it_lead():
    """Fetch actual tasks from IT Lead server's task storage"""
    logger.info("Fetching tasks from IT Lead server")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Call the IT Lead server to get all tasks using the new get_all_tasks tool
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "fetch-all-tasks",
                    "method": "tools/call",
                    "params": {
                        "name": "get_all_tasks",  # Using the new get_all_tasks tool
                        "arguments": {}
                    }
                }
            )

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Fetched tasks response: {result}")

                # Extract tasks from the response
                # Response structure: {"result": {"result": {"tasks": [...], ...}}}
                if "result" in result and "result" in result["result"]:
                    tasks_result = result["result"]["result"]

                    # Format tasks to match the expected structure
                    formatted_tasks = []
                    if "tasks" in tasks_result:
                        for task in tasks_result["tasks"]:
                            metadata = task.get("metadata", {})
                            formatted_tasks.append({
                                "id": task.get("task_id", "unknown"),
                                "title": task.get("title", f"Task: {task.get('task_id', 'unknown')}"),
                                "description": task.get("description", ""),  # Add original description
                                "assignee": task.get("assigned_to", "Unknown"),
                                "status": task.get("status", "pending"),
                                "priority": task.get("priority", "medium"),
                                "progress": task.get("progress_percentage", 0),
                                # the board shows this under the title: it is the
                                # triage signal ("what stopped it / what it waits on")
                                "status_reason": task.get("status_reason") or "",
                                # variant A: an accepted task lands as a PR, so the
                                # board must show where to review it
                                "pr_url": metadata.get("pr_url"),
                                "git_url": metadata.get("git_url"),
                                "deployment_url": metadata.get("deployment_url"),
                                "storage_type": metadata.get("storage_type"),
                                "creation_params": _extract_creation_params(task)
                            })
                    return formatted_tasks
                else:
                    logger.warning("Response doesn't contain expected structure")
                    return []
            else:
                logger.error(f"Failed to fetch tasks from IT Lead: {response.status_code}")
                return []

    except httpx.RequestError as e:
        logger.error(f"Error connecting to IT Lead server: {str(e)}")
        return []
    except Exception as e:
        logger.error(f"Unexpected error fetching tasks: {str(e)}")
        return []

async def fetch_deployments_from_it_lead(status_filter: str = "running"):
    """Fetch deployments from IT Lead server (which proxies to DevOps Engineer)"""
    logger.info(f"Fetching deployments from IT Lead server (status_filter={status_filter})")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Call IT Lead's list_deployments tool (which proxies to DevOps)
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "fetch-deployments",
                    "method": "tools/call",
                    "params": {
                        "name": "list_deployments",
                        "arguments": {"status_filter": status_filter}
                    }
                }
            )

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Fetched deployments response: {result}")

                # Extract deployments from the response
                if "result" in result:
                    deployments_result = result["result"]
                    deployments = deployments_result.get("deployments", [])
                    logger.info(f"Found {len(deployments)} deployments")
                    return deployments
                else:
                    logger.warning("Response doesn't contain expected structure")
                    return []
            else:
                logger.error(f"Failed to fetch deployments from IT Lead: {response.status_code}")
                return []

    except httpx.RequestError as e:
        logger.error(f"Error connecting to IT Lead server: {str(e)}")
        return []
    except Exception as e:
        logger.error(f"Unexpected error fetching deployments: {str(e)}")
        return []


@app.get("/api/tasks")
async def get_tasks():
    """Get list of actual tasks from the system via IT Lead server"""
    tasks = await fetch_tasks_from_it_lead()

    # If no tasks were retrieved from IT Lead, return an empty list
    # rather than hardcoded mock data
    if not tasks:
        logger.info("No tasks retrieved from IT Lead server, returning empty list")
        return []

    # resolve product_id -> product name once, for the creation-params view
    if any((t.get("creation_params") or {}).get("product_id") for t in tasks):
        try:
            res = await _it_lead_tool("list_products", {})
            names = {p["id"]: p["name"] for p in (res.get("products") or [])}
            for t in tasks:
                cp = t.get("creation_params") or {}
                if cp.get("product_id"):
                    cp["product_name"] = names.get(cp["product_id"],
                                                   f"#{cp['product_id']}")
        except Exception as e:
            logger.warning(f"product name resolution failed: {e}")

    return tasks


@app.get("/api/deployments")
async def get_deployments(status_filter: str = "running"):
    """Get list of deployed applications via IT Lead server (proxies to DevOps Engineer).

    Readability rework: every row carries the task's title (tooltip next to the
    clickable task_id), and the product runtime registry is backfilled first so
    a product container is never mistaken for stray task debris."""
    await _adopt_existing_deployments()
    deployments = await fetch_deployments_from_it_lead(status_filter=status_filter)

    # Return deployments list
    if not deployments:
        logger.info("No deployments retrieved, returning empty list")
        return []

    # join title from task_registry (best-effort: no title -> the tab still works)
    try:
        ids = [d.get("task_id") for d in deployments if d.get("task_id")]
        if ids:
            res = await _it_lead_tool("get_task_titles", {"task_ids": ids})
            titles = (res or {}).get("titles") or {}
            for d in deployments:
                d["title"] = titles.get(d.get("task_id"), "")
    except Exception as e:
        logger.info(f"deployment title join skipped: {e}")

    return deployments


# ---------------------------------------------------------------------------
# Generic deployment tester: probe any deployed artifact (MCP / OpenAPI / raw)
# and proxy calls through the backend (CORS-free). SSRF guard: targets must be
# a registered task_deployments URL; request paths join relative to it only.
# ---------------------------------------------------------------------------
import time as _time
from urllib.parse import urljoin

_TESTER_MAX_BODY = 200_000
_mcp_sessions: Dict[str, Any] = {}  # task_id -> {"sid": str, "ts": float}


async def _tester_base_url(task_id: str) -> str:
    """Whitelist lookup: the deployment_url registered for this task."""
    deps = await fetch_deployments_from_it_lead(status_filter="all")
    for d in deps or []:
        if d.get("task_id") == task_id and d.get("deployment_url"):
            url = d["deployment_url"]
            return url if url.endswith("/") else url + "/"
    raise HTTPException(status_code=404,
                        detail=f"no deployment registered for task {task_id}")


def _tester_target(base: str, path: str) -> str:
    p = (path or "").strip()
    if "://" in p or p.startswith("//") or "@" in p:
        raise HTTPException(status_code=400, detail="absolute target not allowed")
    return urljoin(base, p.lstrip("/"))


def _parse_jsonrpc(text: str):
    """Accept plain JSON or SSE ('data: {...}') JSON-RPC bodies."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                continue
    return None


async def _mcp_rpc(client, base, method, params, session_id=None, rpc_id=1):
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    r = await client.post(
        base + "mcp", headers=headers,
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}})
    sid = r.headers.get("mcp-session-id") or session_id
    try:
        data = r.json()
    except Exception:
        data = _parse_jsonrpc(r.text)
    return r.status_code, data, sid


async def _mcp_initialize(client, base):
    return await _mcp_rpc(client, base, "initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "web-tester", "version": "1"}})


@app.post("/api/tester/probe")
async def tester_probe(payload: dict):
    """Detect what the deployed artifact speaks: MCP > OpenAPI > raw HTTP."""
    task_id = (payload or {}).get("task_id")
    if not task_id:
        raise HTTPException(status_code=400, detail="task_id required")
    base = await _tester_base_url(task_id)
    out = {"task_id": task_id, "base_url": base, "mode": "raw"}
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        # 1) MCP handshake + tools/list
        try:
            st, data, sid = await _mcp_initialize(client, base)
            if st == 200 and isinstance(data, dict) and data.get("result", {}).get("serverInfo") is not None:
                st2, tl, _ = await _mcp_rpc(client, base, "tools/list", {}, sid, 2)
                tools = (tl or {}).get("result", {}).get("tools", []) if st2 == 200 else []
                out.update({"mode": "mcp",
                            "server_info": data["result"].get("serverInfo"),
                            "tools": tools})
                return out
        except Exception as e:
            out["mcp_probe_error"] = str(e)[:150]
        # 2) OpenAPI self-description
        try:
            r = await client.get(base + "openapi.json")
            if r.status_code == 200:
                try:
                    spec = r.json()
                except Exception:
                    spec = None
                if isinstance(spec, dict) and "openapi" in spec:
                    out.update({"mode": "openapi", "openapi": spec})
                    return out
        except Exception as e:
            out["openapi_probe_error"] = str(e)[:150]
        # 3) raw fallback: quick GET root for context
        try:
            r = await client.get(base)
            out["root_status"] = r.status_code
        except Exception as e:
            out["root_error"] = str(e)[:150]
    return out


@app.post("/api/tester/mcp")
async def tester_mcp(payload: dict):
    """Run one MCP method against a deployed server; session lifecycle is ours."""
    task_id = (payload or {}).get("task_id")
    method = (payload or {}).get("method")
    if not task_id or not method:
        raise HTTPException(status_code=400, detail="task_id and method required")
    base = await _tester_base_url(task_id)
    sid = (_mcp_sessions.get(task_id) or {}).get("sid")
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        st, data, sid = await _mcp_rpc(client, base, method, payload.get("params"), sid)
        if st != 200 or not isinstance(data, dict) or "error" in data:
            # stale/absent session: re-handshake once and retry
            st, data, sid = await _mcp_initialize(client, base)
            st, data, sid = await _mcp_rpc(client, base, method, payload.get("params"), sid, 2)
        _mcp_sessions[task_id] = {"sid": sid, "ts": _time.time()}
    if isinstance(data, dict) and "error" in data:
        raise HTTPException(status_code=502, detail=json.dumps(data["error"])[:300])
    return {"result": data.get("result") if isinstance(data, dict) else data}


@app.post("/api/tester/request")
async def tester_request(payload: dict):
    """Proxy an arbitrary HTTP call to a whitelisted deployment."""
    task_id = (payload or {}).get("task_id")
    if not task_id:
        raise HTTPException(status_code=400, detail="task_id required")
    base = await _tester_base_url(task_id)
    method = str((payload or {}).get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        raise HTTPException(status_code=400, detail="bad method")
    url = _tester_target(base, (payload or {}).get("path", ""))
    body = (payload or {}).get("body")
    kwargs: Dict[str, Any] = {}
    headers: Dict[str, str] = {}
    if isinstance(body, (dict, list)):
        kwargs["json"] = body
    elif isinstance(body, str) and body.strip():
        kwargs["content"] = body
        headers["Content-Type"] = (payload or {}).get("content_type") or "application/json"
    t0 = _time.perf_counter()
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
        try:
            r = await client.request(method, url, headers=headers, **kwargs)
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=f"request failed: {e}")
    elapsed = round((_time.perf_counter() - t0) * 1000)
    return {"status": r.status_code,
            "elapsed_ms": elapsed,
            "headers": dict(r.headers),
            "body": r.text[:_TESTER_MAX_BODY]}


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str):
    """Одна задача по id (поллеры/вотчеры не должны скачивать весь список)."""
    tasks = await fetch_tasks_from_it_lead()
    for t in tasks or []:
        if t.get("id") == task_id or t.get("task_id") == task_id:
            return t
    raise HTTPException(status_code=404, detail=f"task {task_id} not found")


@app.get("/api/tasks/{task_id}/progress")
async def get_task_progress(task_id: str):
    """Get detailed task progress with MCP-based communication tracking
    
    This endpoint fetches the complete task lifecycle including:
    - Assignment history
    - Agent communications via MCP tools
    - Status changes at each step
    - Tool call results from downstream agents
    """
    logger.info(f"Fetching detailed progress for task: {task_id}")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # First, get the main task info using get_all_tasks
            tasks_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"task-info-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "get_all_tasks",
                        "arguments": {"status_filter": None}
                    }
                }
            )

            if tasks_response.status_code != 200:
                logger.error(f"Failed to fetch task info: {tasks_response.status_code}")
                raise HTTPException(status_code=500, detail="Failed to fetch task information")

            # Get task history
            history_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"task-history-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "get_task_history",
                        "arguments": {"task_id": task_id}
                    }
                }
            )

            if history_response.status_code != 200:
                logger.error(f"Failed to fetch task history: {history_response.status_code}")
                raise HTTPException(status_code=500, detail="Failed to fetch task history")

        # Parse responses
        tasks_data = tasks_response.json()
        history_data = history_response.json()

        # Extract task details from get_all_tasks response
        task_info = None
        if "result" in tasks_data and "result" in tasks_data["result"]:
            for t in tasks_data["result"]["result"].get("tasks", []):
                if t.get("task_id") == task_id:
                    task_info = t
                    break

        # Extract history from get_task_history response
        status_history = []
        activity = []
        if "result" in history_data and "result" in history_data["result"]:
            hist_result = history_data["result"]["result"]
            status_history = hist_result.get("status_history", [])
            activity = hist_result.get("activity", [])

        # Build progress report with MCP communication tracking
        progress_report = {
            "task_id": task_info.get("task_id", task_id) if task_info else task_id,
            "title": task_info.get("title", f"Task: {task_id}") if task_info else "",
            "description": task_info.get("description", "") if task_info else "",
            "status": task_info.get("status", "unknown") if task_info else "unknown",
            "assigned_to": task_info.get("assigned_to", "unassigned") if task_info else "unassigned",
            "priority": task_info.get("priority", "medium") if task_info else "medium",
            "created_at": task_info.get("created_at") if task_info else None,
            "updated_at": task_info.get("updated_at") if task_info else None,
            
            # Status history shows when and how status changed
            "status_history": [
                {
                    "timestamp": entry.get("timestamp"),
                    "status": entry.get("status"),
                    "reason": entry.get("reason")
                }
                for entry in status_history
            ],

            # Team activity log: who was called, when it finished, duration
            "activity": [
                {
                    "ts": entry.get("ts"),
                    "event": entry.get("event"),
                    "agent": entry.get("agent"),
                    "detail": entry.get("detail")
                }
                for entry in activity
            ],
            
            # Metadata contains routing decisions and tool calls
            "metadata": task_info.get("metadata", {}) if task_info else {},
            
            # Progress calculation based on lifecycle stages
            "progress_percent": calculate_task_progress(task_info, status_history) if task_info else 0,
            
            # MCP communication details (from metadata)
            "mcp_communications": extract_mcp_communications(
                task_info.get("metadata", {}) if task_info else {}
            )
        }

        logger.info(f"Progress report generated for {task_id}: status={progress_report['status']}, progress={progress_report['progress_percent']}%")
        return progress_report

    except httpx.RequestError as e:
        logger.error(f"Error connecting to IT Lead server: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead server: {str(e)}")
    except Exception as e:
        logger.error(f"Unexpected error fetching task progress: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


def calculate_task_progress(task_info: Dict[str, Any], status_history: List[Dict]) -> int:
    """Calculate task completion progress based on lifecycle stages"""
    if not task_info or not status_history:
        return 0

    current_status = task_info.get("status", "")
    
    # Define progression weights
    stage_weights = {
        "pending_routing": 5,
        "received": 10,
        "assigned": 20,
        "forwarded": 40,
        "in_progress": 60,
        "completed": 100,
        "failed": 80,  # Partial progress even on failure
    }
    
    return stage_weights.get(current_status, 5)


def extract_mcp_communications(metadata: Dict[str, Any]) -> List[Dict]:
    """Extract MCP communication details from task metadata"""
    communications = []
    
    if not metadata:
        return communications
    
    # Extract routing decision (initial assignment)
    routing_decision = metadata.get("routing_decision", {})
    if routing_decision:
        communications.append({
            "type": "route_assignment",
            "timestamp": None,  # Will be filled from status_history
            "rule_id": routing_decision.get("matched_rule_id"),
            "confidence": routing_decision.get("confidence"),
            "requires_llm_planning": routing_decision.get("requires_llm_planning", False),
            "assigned_to": metadata.get("llm_plan", {}).get("primary_agent") if metadata.get("llm_plan") else None
        })
    
    # Extract LLM planning details if present
    llm_plan = metadata.get("llm_plan")
    if llm_plan:
        communications.append({
            "type": "llm_planning",
            "timestamp": llm_plan.get("timestamp"),
            "primary_agent": llm_plan.get("primary_agent"),
            "sequence": llm_plan.get("sequence", []),
            "tools": llm_plan.get("tools", {}),
            "reasoning": llm_plan.get("reasoning")
        })
    
    # Extract tool call details
    tool_call = metadata.get("tool_call")
    if tool_call:
        communications.append({
            "type": "tool_execution",
            "method": tool_call,
            "arguments": metadata.get("original_arguments", {})
        })
    
    return communications


@app.post("/api/tasks/{task_id}/permission")
async def resolve_task_permission(task_id: str, payload: dict):
    """Answer a pending opencode permission ask that blocks the task's agent."""
    decision = (payload or {}).get("decision")
    if decision not in ("once", "always", "reject"):
        raise HTTPException(status_code=400, detail="decision must be once|always|reject")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={"jsonrpc": "2.0", "id": f"perm-{task_id}",
                      "method": "tools/call",
                      "params": {"name": "resolve_permission",
                                 "arguments": {"task_id": task_id, "decision": decision}}}
            )
            data = r.json().get("result", {})
            if isinstance(data, dict) and isinstance(data.get("result"), dict):
                data = data["result"]
            if isinstance(data, dict) and data.get("error"):
                raise HTTPException(status_code=409, detail=str(data["error"])[:200])
            logger.info(f"permission for {task_id}: {decision} -> {data}")
            return {"ok": bool(isinstance(data, dict) and data.get("success")), "decision": decision}
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"IT Lead unreachable: {e}")


def _artifact_info(task_id: str, a):
    """Artifact block for the task dialog: metadata as published by the
    pipeline + live availability of the file on disk. When the task was
    deleted the dir is gone -> available=False, the frontend disables the
    download but keeps hash+size for integrity comparison."""
    if not isinstance(a, dict) or not a.get("url"):
        return None
    info = dict(a)
    name = os.path.basename(str(a.get("filename") or ""))
    fp = os.path.join(ARTIFACTS_DIR, task_id, name) if name else ""
    info["available"] = bool(fp and os.path.isfile(fp))
    return info


@app.get("/api/tasks/{task_id}/history")
async def get_task_history(task_id: str):
    """Get task history from IT Lead server"""
    logger.info(f"Fetching history for task: {task_id}")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"history-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "get_task_history",
                        "arguments": {
                            "task_id": task_id
                        }
                    }
                }
            )

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Task history response: {result}")
                
                if "result" in result and "result" in result["result"]:
                    history_result = result["result"]["result"]
                    
                    # Format the history for the frontend
                    formatted_history = {
                        "task_id": history_result.get("task_id", task_id),
                        "title": history_result.get("title", ""),
                        "current_status": history_result.get("current_status", "unknown"),
                        "submitter": history_result.get("submitter", "unknown"),
                        "submitter_type": history_result.get("submitter_type", "unknown"),
                        "transport_channel": history_result.get("transport_channel", "unknown"),
                        "assigned_to": history_result.get("assigned_to", "unassigned"),
                        "created_at": history_result.get("created_at"),
                        "updated_at": history_result.get("updated_at"),
                        "status_history": history_result.get("status_history", []),
                        "activity": history_result.get("activity", []),
                        "pending_permission": history_result.get("pending_permission"),
                        "screenshots": history_result.get("screenshots"),
                        "artifact": _artifact_info(task_id, history_result.get("artifact"))
                    }
                    return formatted_history
                else:
                    logger.warning("Unexpected response format")
                    return {"error": "Unexpected response format"}
            else:
                logger.error(f"Failed to fetch task history: {response.status_code}")
                raise HTTPException(status_code=500, detail="Failed to fetch task history")

    except httpx.RequestError as e:
        logger.error(f"Error connecting to IT Lead server: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead server: {str(e)}")
    except Exception as e:
        logger.error(f"Unexpected error fetching task history: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@app.get("/api/tasks/progress")
async def get_all_tasks_with_progress():
    """Get all tasks with their progress information via MCP
    
    This endpoint provides a comprehensive view of all tasks including:
    - Basic task info (title, assignee, status)
    - Progress percentage based on lifecycle
    - Status history timeline
    - MCP communication details from metadata
    """
    logger.info("Fetching all tasks with progress information")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Get all tasks via IT Lead's get_all_tasks tool (MCP-based)
            response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "all-tasks-progress",
                    "method": "tools/call",
                    "params": {
                        "name": "get_all_tasks",
                        "arguments": {"status_filter": None}
                    }
                }
            )

            if response.status_code != 200:
                logger.error(f"Failed to fetch tasks: {response.status_code}")
                raise HTTPException(status_code=500, detail="Failed to fetch tasks")

        result = response.json()

        # Extract tasks and format with progress
        tasks_with_progress = []
        if "result" in result and "result" in result["result"]:
            for task_data in result["result"]["result"].get("tasks", []):
                status_history = task_data.get("status_history", [])
                
                # Calculate progress based on current status
                current_status = task_data.get("status", "")
                stage_weights = {
                    "pending_routing": 5,
                    "received": 10,
                    "assigned": 20,
                    "forwarded": 40,
                    "in_progress": 60,
                    "completed": 100,
                    "failed": 80
                }
                
                progress_percent = stage_weights.get(current_status, 5)
                
                # Extract MCP communications from metadata
                mcp_communications = extract_mcp_communications(
                    task_data.get("metadata", {})
                )

                tasks_with_progress.append({
                    "task_id": task_data.get("task_id"),
                    "title": task_data.get("title"),
                    "description": task_data.get("description"),
                    "status": current_status,
                    "assigned_to": task_data.get("assigned_to"),
                    "priority": task_data.get("priority", "medium"),
                    "progress_percent": progress_percent,
                    "created_at": task_data.get("created_at"),
                    "updated_at": task_data.get("updated_at"),
                    "status_history": [
                        {
                            "timestamp": entry.get("timestamp"),
                            "status": entry.get("status"),
                            "reason": entry.get("reason")
                        }
                        for entry in status_history
                    ],
                    "mcp_communications": mcp_communications,
                    "metadata": task_data.get("metadata", {})
                })

        logger.info(f"Retrieved {len(tasks_with_progress)} tasks with progress info")
        return {"tasks": tasks_with_progress, "total": len(tasks_with_progress)}

    except httpx.RequestError as e:
        logger.error(f"Error connecting to IT Lead server: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error connecting to IT Lead server: {str(e)}")
    except Exception as e:
        logger.error(f"Unexpected error fetching tasks with progress: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@app.post("/api/dashboard/view")
async def get_dashboard_data(request: ProjectDashboardRequest):
    """Get project dashboard data - for now, return a simple response"""
    logger.info(f"Getting dashboard data for view: {request.dashboard_view}")

    # In a real implementation, this would call the IT Lead server
    # For now, return mock data
    return {
        "dashboard_view": request.dashboard_view,
        "time_range": request.time_range,
        "project_filters": request.project_filters,
        "custom_metrics": request.custom_metrics,
        "data": {
            "projects": 3,
            "active_tasks": 12,
            "completed_tasks": 8,
            "team_members_online": 4,
            "overall_progress": 68
        }
    }


# ============================================================================
# Dynamic Planning System Endpoints
# ============================================================================

@app.get("/api/planner/agents")
async def get_all_agents_from_registry():
    """
    Get all available agents from MCP registry using dynamic discovery
    
    This endpoint fetches agents directly from the registry without
    any hardcoded mappings, providing a complete view of all available agents.
    """
    try:
        planner = get_planner()
        agents = await planner.get_available_agents()
        
        logger.info(f"Discovered {len(agents)} agents from registry")
        return {
            "success": True,
            "agents": agents,
            "count": len(agents)
        }
    except Exception as e:
        logger.error(f"Error fetching agents from registry: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch agents: {str(e)}")


class TaskRoutingRequest(BaseModel):
    """Request for task routing"""
    task_id: str
    title: str
    description: str
    context: Optional[dict] = None


class TaskRoutingResponse(BaseModel):
    """Response for task routing"""
    success: bool
    task_id: str
    plan: Dict[str, Any]
    agents: List[Dict[str, Any]]
    routing_confidence: float
    complexity: str


@app.post("/api/planner/route", response_model=TaskRoutingResponse)
async def route_task_dynamic(request: TaskRoutingRequest):
    """
    Route a task using dynamic planning with LLM
    
    This endpoint uses the dynamic planning system to:
    1. Fetch all available agents from MCP registry
    2. Get comprehensive capabilities for each agent
    3. Use LLM to generate an execution plan
    4. Select optimal agent(s) for task execution
    
    Returns the routing decision with explanation.
    """
    try:
        planner = get_planner()
        
        task = {
            "id": request.task_id,
            "title": request.title,
            "description": request.description,
            "context": request.context or {}
        }
        
        routing_decision = await planner.route_task(task)
        
        if not routing_decision.get("success"):
            return TaskRoutingResponse(
                success=False,
                task_id=request.task_id,
                plan={},
                agents=[],
                routing_confidence=0.0,
                complexity="unknown"
            )
        
        plan = routing_decision.get("plan", {})
        
        return TaskRoutingResponse(
            success=True,
            task_id=request.task_id,
            plan=plan,
            agents=routing_decision.get("agents", []),
            routing_confidence=plan.get("confidence", 0.0),
            complexity=plan.get("complexity", "unknown")
        )
    except Exception as e:
        logger.error(f"Error routing task: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to route task: {str(e)}")


class DynamicPlanPreviewRequest(BaseModel):
    """Request for dynamic plan preview"""
    task_id: str
    title: str
    description: str
    context: Optional[dict] = None


@app.post("/api/planner/preview")
async def preview_dynamic_plan(request: DynamicPlanPreviewRequest):
    """
    Preview the dynamic planning process without executing the task
    
    This endpoint shows what the dynamic planner would do:
    - Which agents would be selected
    - What the execution plan would look like
    - Why these agents were chosen
    
    Useful for understanding and debugging the routing decision.
    """
    try:
        planner = get_planner()
        
        task = {
            "id": request.task_id,
            "title": request.title,
            "description": request.description,
            "context": request.context or {}
        }
        
        # Get available agents
        agents = await planner.get_available_agents()
        
        # Get plan preview (without executing the task)
        plan = await planner.plan_generator.generate_task_plan(task, agents)
        
        return {
            "success": True,
            "task_id": request.task_id,
            "plan": plan,
            "agents": agents,
            "preview": True
        }
    except Exception as e:
        logger.error(f"Error previewing dynamic plan: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to preview plan: {str(e)}")


@app.get("/api/planner/agents/{agent_name}")
async def get_agent_detail_dynamic(agent_name: str):
    """
    Get detailed information about a specific agent from registry
    
    This endpoint fetches the full agent information from the registry,
    including all capabilities, tools, resources, and prompts.
    """
    try:
        planner = get_planner()
        agents = await planner.get_available_agents()
        
        # Find the requested agent
        agent = next((a for a in agents if a["name"] == agent_name), None)
        
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent not found: {agent_name}")
        
        return agent
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching agent detail: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch agent: {str(e)}")


@app.get("/api/results/list")
async def list_results(
    task_id: Optional[str] = None,
    agent: Optional[str] = None,
    limit: int = 100
):
    """List stored results with optional filtering"""
    try:
        router = get_result_router()
        results = router.list_results(task_id=task_id, agent=agent)
        
        # Limit results
        return {"results": results[:limit]}
    except Exception as e:
        logger.error(f"Error listing results: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to list results: {str(e)}")


@app.get("/api/results/get")
async def get_result(task_id: str, result_type: str = "code"):
    """Get a specific stored result"""
    try:
        router = get_result_router()
        content = router.get_result(task_id, result_type)
        
        if content is None:
            raise HTTPException(status_code=404, detail=f"Result not found: {task_id}")
        
        return {"task_id": task_id, "result": content, "type": result_type}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting result: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to get result: {str(e)}")


@app.get("/api/results/git/history")
async def get_git_history(task_id: str):
    """Get Git history for a task result"""
    try:
        storage = get_git_storage()
        repo = storage._get_git_repo()
        
        if not repo:
            raise HTTPException(status_code=404, detail="Git repository not available")
        
        from git import Git
        git = Git(storage.repo_path)
        
        # Get log for task directory
        log = git.log("--oneline", f"results/{task_id}/")
        
        return {
            "task_id": task_id,
            "history": [
                {"sha": line.split()[0], "message": " ".join(line.split()[1:])}
                for line in log.strip().split("\n") if line
            ]
        }
    except ImportError:
        raise HTTPException(status_code=500, detail="GitPython not installed. Install with: pip install GitPython")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting git history: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to get git history: {str(e)}")




# ============================================================================
# HTTP Git File Access Endpoints  
# ============================================================================

def _results_dir(task_id: str) -> str:
    """Local clone of the results repo for a task dir; refreshed best-effort
    so the browser never shows a stale tree."""
    import subprocess
    repo = "/tmp/mcp-vibe-coding-git/repo"
    try:
        subprocess.run(["git", "-C", repo, "pull", "-q"], capture_output=True, timeout=25)
    except Exception:
        pass
    d = os.path.join(repo, "results", task_id)
    if not os.path.isdir(d):
        d = os.path.join((os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3])),
                         "mcp-results", "results", task_id)
    return d


@app.get("/api/git/files/{task_id:path}")
async def get_git_file(task_id: str):
    """Serve files from Git repository via HTTP"""
    logger.info(f"Serving Git file: {task_id}")
    try:
        parts = task_id.split("/", 1)
        if len(parts) != 2:
            raise HTTPException(status_code=400, detail="Invalid path. Use: {task_uuid}/{filename}")
        task_uuid, filename = parts
        task_dir = os.path.normpath(_results_dir(task_uuid))
        file_path = os.path.normpath(os.path.join(task_dir, filename))
        # traversal guard: must stay inside the task's results directory
        if not file_path.startswith(task_dir + os.sep) or not os.path.isfile(file_path):
            raise HTTPException(status_code=404, detail="File not found")
        with open(file_path, 'rb') as f:
            content = f.read()
        ext = '.' + filename.split('.')[-1] if '.' in filename else ''
        ct = {'.md':'text/markdown','.html':'text/html','.css':'text/css','.js':'application/javascript','.json':'application/json','.yaml':'text/yaml','.yml':'text/yaml','.py':'text/x-python','.txt':'text/plain','.svg':'image/svg+xml','.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg','.gif':'image/gif','.webp':'image/webp','.ico':'image/vnd.microsoft.icon'}.get(ext, 'application/octet-stream')
        from fastapi.responses import Response
        return Response(content=content, media_type=ct, headers={"Content-Disposition": f"inline; filename={os.path.basename(filename)}"})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving Git file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/git/browse/{task_id}")
async def browse_git_directory(task_id: str):
    """List every file in the task's artifact tree (recursive, relative paths)."""
    logger.info(f"Browsing Git directory: {task_id}")
    try:
        dir_path = _results_dir(task_id)
        if not os.path.isdir(dir_path):
            raise HTTPException(status_code=404, detail="Task not found")
        files = []
        for root, dirs, fs in os.walk(dir_path):
            dirs[:] = sorted(d for d in dirs
                             if not d.startswith(".") and d != "__pycache__")
            for f in sorted(fs):
                if f.startswith("."):
                    continue
                rel = os.path.relpath(os.path.join(root, f), dir_path).replace("\\", "/")
                full = os.path.join(root, f)
                files.append({"name": rel,
                              "type": "file",
                              "size": os.path.getsize(full),
                              "url": f"/api/git/files/{task_id}/{rel}"})
        return {"task_id": task_id, "files": files}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error browsing directory: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/tasks/{task_id}/redeploy")
async def redeploy_task(task_id: str):
    """Redeploy a task that has a git_url but no active deployment"""
    logger.info(f"Redeploying task: {task_id}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # First get the task to fetch git_url
            tasks_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"get-task-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "get_all_tasks",
                        "arguments": {"status_filter": None}
                    }
                }
            )
            
            if tasks_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to fetch task information")
            
            tasks_result = tasks_response.json()
            inner = tasks_result.get("result", {})
            tasks = inner.get("tasks") or inner.get("result", {}).get("tasks", [])
            task = next((t for t in tasks if t.get("task_id") == task_id), None)
            
            if not task:
                raise HTTPException(status_code=404, detail="Task not found")
            
            git_url = task.get("metadata", {}).get("git_url")
            if not git_url:
                raise HTTPException(status_code=400, detail="Task has no git_url")
            
            # Call DevOps directly to deploy from git
            deploy_response = await client.post(
                f"http://{DEVOPS_HOST}:{DEVOPS_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"deploy-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "deploy_web_application",
                        "arguments": {
                            "task_id": task_id,
                            "git_url": git_url,
                            "container_port": 5000
                        }
                    }
                }
            )
            
            if deploy_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to deploy")
            
            deploy_result = deploy_response.json()
            
            return {
                "success": True,
                "message": "Task redeployed successfully",
                "deployment": deploy_result.get("result", {})
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error redeploying task: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/deployments/{task_id}/start")
async def start_deployment(task_id: str):
    """Start a stopped deployment"""
    logger.info(f"Starting deployment for task: {task_id}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Get deployment info from list_deployments
            list_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"list-deployments-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "list_deployments",
                        "arguments": {"status_filter": "all"}
                    }
                }
            )
            
            if list_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to get deployment list")
            
            list_result = list_response.json()
            deployments = list_result.get("result", {}).get("deployments", [])
            deployment = next((d for d in deployments if d.get("task_id") == task_id), None)
            
            if not deployment:
                raise HTTPException(status_code=404, detail="Deployment not found")
            
            container_id = deployment.get("container_id") or f"deploy-{task_id}"
            
            # Start the container via DevOps
            start_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"start-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "start_deployment",
                        "arguments": {"container_id": container_id}
                    }
                }
            )
            
            if start_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to start deployment")
            
            start_result = start_response.json()
            if "error" in start_result.get("result", {}):
                raise HTTPException(status_code=500, detail=start_result["result"]["error"])
            
            return {
                "success": True,
                "message": "Deployment started successfully"
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error starting deployment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/deployments/{task_id}/stop")
async def stop_deployment(task_id: str):
    """Stop a running deployment"""
    logger.info(f"Stopping deployment for task: {task_id}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # First try to get deployments list to find container_id
            list_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"list-deployments-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "list_deployments",
                        "arguments": {"status_filter": "all"}
                    }
                }
            )
            
            logger.info(f"List deployments response status: {list_response.status_code}")
            
            if list_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to get deployment list")
            
            list_result = list_response.json()
            logger.info(f"List deployments result: {list_result}")
            
            deployments = list_result.get("result", {}).get("deployments", [])
            logger.info(f"Found {len(deployments)} deployments")
            
            deployment = next((d for d in deployments if d.get("task_id") == task_id), None)
            
            if not deployment:
                logger.warning(f"Deployment {task_id} not found in list")
                raise HTTPException(status_code=404, detail="No container ID found")
            
            container_id = deployment.get("container_id") or f"deploy-{task_id}"
            logger.info(f"Found container_id: {container_id}")
            
            # Stop deployment using task_id (DevOps stop_deployment expects task_id)
            stop_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"stop-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "stop_deployment",
                        "arguments": {"task_id": task_id}
                    }
                }
            )
            
            logger.info(f"Stop response: {stop_response.json()}")
            
            if stop_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to stop deployment")
            
            stop_result = stop_response.json()
            if "error" in stop_result.get("result", {}):
                raise HTTPException(status_code=500, detail=stop_result["result"]["error"])
            
            return {
                "success": True,
                "message": "Deployment stopped successfully"
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error stopping deployment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/deployments/{task_id}")
async def delete_deployment(task_id: str):
    """Delete/remove a deployment"""
    logger.info(f"Deleting deployment for task: {task_id}")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Get deployment info from list_deployments
            list_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"list-deployments-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "list_deployments",
                        "arguments": {"status_filter": "all"}
                    }
                }
            )
            
            if list_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to get deployment list")
            
            list_result = list_response.json()
            deployments = list_result.get("result", {}).get("deployments", [])
            deployment = next((d for d in deployments if d.get("task_id") == task_id), None)
            
            if not deployment:
                raise HTTPException(status_code=404, detail="Deployment not found")
            
            container_id = deployment.get("container_id") or f"deploy-{task_id}"
            
            # Delete the container via DevOps
            delete_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": f"delete-{task_id}",
                    "method": "tools/call",
                    "params": {
                        "name": "delete_deployment",
                        "arguments": {"container_id": container_id}
                    }
                }
            )
            
            if delete_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to delete deployment")
            
            delete_result = delete_response.json()
            if "error" in delete_result.get("result", {}):
                raise HTTPException(status_code=500, detail=delete_result["result"]["error"])

            # The container is gone: clear deployment_url on the task, otherwise
            # the Tasks-tab redeploy button (git_url && !deployment_url) never
            # appears after a delete.
            try:
                await _it_lead_tool("clear_deployment_url", {"task_id": task_id})
            except Exception as e:
                logger.warning(f"clear_deployment_url after delete failed: {e}")

            return {
                "success": True,
                "message": "Deployment deleted successfully"
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting deployment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/tasks/refresh-status")
async def refresh_task_status():
    """Refresh all task statuses from IT Lead server"""
    logger.info("Refreshing task statuses from IT Lead server")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Trigger IT Lead to refresh task statuses
            refresh_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "refresh-tasks",
                    "method": "tools/call",
                    "params": {
                        "name": "get_all_tasks",
                        "arguments": {"status_filter": None}
                    }
                }
            )
            
            if refresh_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to refresh tasks")
            
            return {
                "success": True,
                "message": "Task statuses refreshed successfully"
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing task statuses: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/deployments/refresh")
async def refresh_deployments():
    """Refresh deployment list from DevOps Engineer"""
    logger.info("Refreshing deployments from DevOps Engineer")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            refresh_response = await client.post(
                f"http://{IT_LEAD_HOST}:{IT_LEAD_PORT}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": "refresh-deployments",
                    "method": "tools/call",
                    "params": {
                        "name": "list_deployments",
                        "arguments": {"status_filter": "all"}
                    }
                }
            )
            
            if refresh_response.status_code != 200:
                raise HTTPException(status_code=500, detail="Failed to refresh deployments")
            
            return {
                "success": True,
                "message": "Deployments refreshed successfully"
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing deployments: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)