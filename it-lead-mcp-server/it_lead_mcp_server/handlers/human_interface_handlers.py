"""
Human Interface Handlers for IT Lead MCP Server
Implements human interface capabilities for software development teams
"""
from pathlib import Path
import json
import os
import time
import datetime
from typing import Dict, Any, List, Optional
from ..utils.json_rpc import JsonRpcHandler


def apply_human_answers(cl, norm, env_set, secret_set, answered_by):
    """Write human answers into the clarification list; return (updated,
    overridden). Arbitration (design v4, test 9): a pending item is answered
    as before; an item the HOST auto-answered (answered_by not human) is
    overwritten — the human always wins inside the window. An item already
    answered by a human is left alone (re-submits don't churn). Mutates cl."""
    updated, overridden = 0, []
    for c in cl:
        if c.get("field") not in norm:
            continue
        auto_before = (c.get("status") == "answered"
                       and not str(c.get("answered_by") or "").startswith("human"))
        if c.get("status") != "pending" and not auto_before:
            continue
        c["status"] = "answered"
        c["answer"] = norm[c["field"]]
        c["answered_at"] = time.time()
        c["answered_by"] = answered_by
        c["in_env"] = c["field"] in env_set
        c["is_secret"] = c["field"] in secret_set
        c.pop("answer_source", None)
        updated += 1
        if auto_before:
            overridden.append(c["field"])
    return updated, overridden


class HumanInterfaceHandlers:
    """Handles human interface specific MCP server methods for software development teams"""

    def __init__(self, llm_client=None, agent_registry=None, task_storage=None, task_assignment_manager=None):
        self.llm_client = llm_client
        self.agent_registry = agent_registry
        self.task_storage = task_storage
        self.task_assignment_manager = task_assignment_manager
        
        # Human interface tools
        self.tools = [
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
                "name": "request_task_rework",
                "description": "Request rework on a completed task that is not acceptable",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "ID of the completed task requiring rework"},
                        "issue_description": {"type": "string", "description": "Description of the issue or why rework is needed"},
                        "additional_comments": {"type": "string", "description": "Optional additional comments for the developer"},
                        "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"], "description": "Priority for the rework", "default": "medium"}
                    },
                    "required": ["task_id", "issue_description"]
                }
            },
            {
                "name": "cancel_task",
                "description": "Stop an active task (submitted/in_progress/review/"
                               "awaiting_input/rework_in_progress/needs_revision): "
                               "marks it cancelled and aborts the coder's running "
                               "opencode build session. Cancelled is terminal - the "
                               "unwinding pipeline will not mark it failed.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"]
                }
            },
            {
                "name": "restart_task",
                "description": "Restart a failed/needs_revision task from a sensible step "
                               "without redoing the whole pipeline: 'auto' infers the "
                               "failed step from artifacts/activity; 'build' resumes the "
                               "coder (live opencode workspace) or rebuilds from the "
                               "artifact tree; 'gates' reruns QA/security/docs on the "
                               "existing artifact; 'deploy' reruns only deployment.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task to restart"},
                        "from_step": {"type": "string",
                                      "enum": ["auto", "build", "gates", "deploy",
                                               "finalize"],
                                      "description": "Step to restart from",
                                      "default": "auto"}
                    },
                    "required": ["task_id"]
                }
            },
            {
                "name": "run_requirements_step",
                "description": "P10 step A on demand (manual entry): run the "
                               "requirements-engineer ambiguity analysis for a "
                               "task. Same code path, same skipped-reasons "
                               "(service_unavailable/criteria_not_met/"
                               "too_many_blockers) and the same shared clarify "
                               "pool (<=3, with source) as the pipeline.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"]
                }
            },
            {
                "name": "answer_clarification",
                "description": "Answer clarification question(s) the pipeline asked the requestor "
                               "(task in awaiting_input). Answers are injected into re-planning.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task the questions belong to"},
                        "answers": {"type": "object",
                                    "description": "map of FIELD (as asked) -> answer text"},
                        "env_fields": {"type": "array", "items": {"type": "string"},
                                       "description": "answered FIELDS to inject into the "
                                                      "container env at deploy (metadata.deploy_env)"},
                        "secret_fields": {"type": "array", "items": {"type": "string"},
                                          "description": "answered FIELDS that are secrets: "
                                                         "masked in prompts, env-only"},
                        "answered_by": {"type": "string", "description": "Who answered",
                                        "default": "human_operator"}
                    },
                    "required": ["task_id", "answers"]
                }
            },
            {
                "name": "get_pending_clarifications",
                "description": "List unanswered clarification questions across tasks "
                               "plus recent notify_done pages (published artifacts) "
                               "(for the requestor's notification bell).",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "get_deploy_env",
                "description": "Runtime env vars the requestor set for a task "
                               "(metadata.deploy_env). DevOps merges these into the "
                               "container environment at deploy; exposed as a tool so "
                               "other services never read the task DB directly.",
                "inputSchema": {"type": "object",
                                "properties": {"task_id": {"type": "string"}},
                                "required": ["task_id"]}
            },
            {
                "name": "clear_deployment_url",
                "description": "Drop deployment_url from task metadata after the "
                               "deployment was stopped/deleted (task owner exposes this "
                               "so devops never writes to the task DB directly).",
                "inputSchema": {"type": "object",
                                "properties": {"task_id": {"type": "string"}},
                                "required": ["task_id"]}
            },
            {
                "name": "request_self_fix",
                "description": "File a complaint about the platform's own UI/code; the "
                               "team fixes a whitelisted snapshot and the diff awaits "
                               "human approval in the bell.",
                "inputSchema": {"type": "object", "properties": {
                    "complaint": {"type": "string"},
                    "area": {"type": "string", "description": "whitelisted area, e.g. web-ui-frontend"}},
                    "required": ["complaint"]}
            },
            {
                "name": "get_selffix_queue",
                "description": "Self-fix items: diffs awaiting review plus recent history.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "get_selffix_diff",
                "description": "Full diff text of one self-fix item.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"}},
                                "required": ["id"]}
            },
            {
                "name": "approve_selffix",
                "description": "Merge an approved self-fix diff into the live repo "
                               "(whitelist re-checked; verifier watches the commit).",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"}},
                                "required": ["id"]}
            },
            {
                "name": "reject_selffix",
                "description": "Reject a self-fix diff with a short reason.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"},
                                               "reason": {"type": "string"}},
                                "required": ["id"]}
            },
            {
                "name": "archive_task",
                "description": "Archive (hide, lossless) or unarchive a task.",
                "inputSchema": {"type": "object", "properties": {
                    "task_id": {"type": "string"},
                    "archived": {"type": "boolean"}},
                    "required": ["task_id"]}
            },
            {
                "name": "delete_task",
                "description": "Delete a task: snapshot to trash, purge work "
                               "state and results/<task>. Requires confirm=task_id.",
                "inputSchema": {"type": "object", "properties": {
                    "task_id": {"type": "string"},
                    "confirm": {"type": "string"}},
                    "required": ["task_id", "confirm"]}
            },
            {
                "name": "list_products",
                "description": "Products (github is the source of truth, .187 is "
                               "the backup mirror); each entry carries "
                               "consistency_warnings for mirror/github divergence.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "list_product_files",
                "description": "Read-only file listing of a product mirror (main).",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"}}, "required": ["id"]}
            },
            {
                "name": "get_product_file",
                "description": "Read one text file from a product mirror (capped).",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"},
                    "path": {"type": "string"}}, "required": ["id", "path"]}
            },
            {
                "name": "import_product",
                "description": "Create a product: github repo is created/linked "
                               "and becomes the source of truth (mirror=work=github); "
                               ".187 is the backup mirror. Without GITHUB_PAT the "
                               "product falls back to .187 with origin=ssh_fallback. "
                               "Seeds from a git URL or a results/<task_id> seed.",
                "inputSchema": {"type": "object", "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "source_url": {"type": "string"},
                    "seed_task_id": {"type": "string"},
                    "readonly": {"type": "boolean",
                                 "description": "upstream is pull-only (third-party "
                                                "repo we can never push to)"}},
                    "required": ["name"]}
            },
            {
                "name": "publish_product",
                "description": "Human-only: push a product mirror to a new GitHub "
                               "repo (requires confirm='publish').",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"},
                    "github_repo": {"type": "string"},
                    "private": {"type": "boolean"},
                    "confirm": {"type": "string"}},
                    "required": ["id", "confirm"]}
            },
            {
                "name": "check_upstream",
                "description": "Read-only diagnosis of a product mirror vs its "
                               "upstream (imported source or GitHub): verdict "
                               "(up_to_date/behind/ahead_only/diverged), commit "
                               "lists, diffstat, rollback tags.",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"}}, "required": ["id"]}
            },
            {
                "name": "pull_upstream",
                "description": "Human-only: apply upstream into the product mirror. "
                               "mode: ff | merge | rebase | overwrite (overwrite "
                               "discards our commits, needs confirm=product name). "
                               "Mirror is tagged pre-sync-<ts> before any change.",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"},
                    "mode": {"type": "string", "enum": ["ff", "merge", "rebase",
                                                        "overwrite"]},
                    "confirm": {"type": "string"}},
                    "required": ["id", "mode"]}
            },
            {
                "name": "rollback_upstream",
                "description": "Human-only: reset the product mirror's main back "
                               "to a pre-sync-<ts> tag (undo a bad pull).",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"},
                    "tag": {"type": "string"}}, "required": ["id", "tag"]}
            },
            {
                "name": "check_product_consistency",
                "description": "Compare a product's mirror_url/work_url/github_url: "
                               "a mirror that diverges from github risks stale-tree "
                               "PRs (the .187 trap).",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"}}, "required": ["id"]}
            },
            {
                "name": "migrate_products",
                "description": "Explicit (never automatic) migration of products "
                               "still on the .187 ssh mirror over to github. "
                               "Returns a per-product report {id,name,action}.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "product_env_status",
                "description": "Expected PRODUCT_<NAME>_ENV_* runtime variables of "
                               "a product and whether each is set (presence only, "
                               "NEVER values).",
                "inputSchema": {"type": "object", "properties": {
                    "id": {"type": "integer"}}, "required": ["id"]}
            },
            {
                "name": "get_pipeline_alerts",
                "description": "Recent pipeline incidents (rework rejections, "
                               "self-fix failures, clarification timeouts, recovered "
                               "artifacts) within the last 48 hours.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "get_retro_digest",
                "description": "Latest nightly retro report: team health snapshot "
                               "(tasks/gates/reworks/stuck) for the notification bell.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "get_retro_proposals",
                "description": "Improvement proposals from the retro proposer "
                               "(status=proposed awaiting approval, plus recent history).",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "approve_retro_proposal",
                "description": "Approve a retro proposal: R1 convention/planner notes are "
                               "applied to the learned-convention files; R2 is recorded.",
                "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}},
                                "required": ["id"]}
            },
            {
                "name": "reject_retro_proposal",
                "description": "Reject a retro proposal with a short reason.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"},
                                               "reason": {"type": "string"}},
                                "required": ["id"]}
            },
            {
                "name": "adopt_existing_deployments",
                "description": "Backfill the product runtime registry: bind live "
                               "deploy-task-* containers to their product "
                               "(products.deploy_container/deploy_port/deploy_url). "
                               "Idempotent; no-op when every product is already bound.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "list_product_runtimes",
                "description": "Per product: name, runtime status "
                               "(running/exited/none), stable URL, port and the "
                               "last deploying task (id + title). For the "
                               "Deployments tab «Продукты» section.",
                "inputSchema": {"type": "object", "properties": {}}
            },
            {
                "name": "get_product_runtime",
                "description": "Runtime of one product: "
                               "{container, status, url, port}.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"}},
                                "required": ["id"]}
            },
            {
                "name": "control_product_runtime",
                "description": "docker start/stop/restart of the product's own "
                               "container. A start/restart whose saved port is "
                               "taken rebinds to the nearest free PORT_POOL "
                               "port. force_new_port=true moves it even when "
                               "the saved port looks free. Errors come back "
                               "as plain text.",
                "inputSchema": {"type": "object",
                                "properties": {"id": {"type": "integer"},
                                               "action": {"type": "string",
                                                          "enum": ["start", "stop",
                                                                   "restart"]},
                                               "force_new_port": {
                                                   "type": "boolean"}},
                                "required": ["id", "action"]}
            },
            {
                "name": "get_task_titles",
                "description": "{task_id: title} from task_registry for the "
                               "given task ids (Deployments tab tooltips).",
                "inputSchema": {"type": "object",
                                "properties": {"task_ids": {"type": "array",
                                                            "items": {"type": "string"}}},
                                "required": ["task_ids"]}
            },
            {
                "name": "answer_env_proposal",
                "description": "Answer a pending env_proposal bell page: the "
                               "pipeline detected PRODUCT_<NAME>_ENV_* variables "
                               "the product reads but the host .env does not "
                               "declare, resolved them from the platform "
                               "context, and only asks for a DECISION. "
                               "answer='применить всё' | 'применить, но VAR=другое' "
                               "| 'отклонить'. On 'применить' the lines are "
                               "written into the host .env (idempotent, "
                               ".env.bak-<ts> backup) and env_applied is logged.",
                "inputSchema": {"type": "object",
                                "properties": {"task_id": {"type": "string"},
                                               "id": {"type": "string",
                                                      "description": "proposal id "
                                                                     "(optional: the "
                                                                     "pending one)"},
                                               "answer": {"type": "string"}},
                                "required": ["task_id", "answer"]}
            }
        ]

        self.resources = [
            {
                "uri": "it-lead://resource/progress-report",
                "name": "Progress Report",
                "description": "Comprehensive project progress report"
            }
        ]

    def register_handlers(self, rpc_handler: JsonRpcHandler):
        """Register human interface handlers with the RPC handler"""
        # Note: Do NOT register tools/call here - the main handler in extended_server_handlers.py
        # is responsible for routing tool calls to this module. Registering tools/call here
        # would override the main handler and prevent proper task storage.

    def handle_tools_call(self, params: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Handle tools/call request for human interface tools"""
        if params is None:
            params = {}

        tool_name = params.get("name") or params.get("tool")
        tool_arguments = params.get("arguments", {})

        # Find the tool in human interface tools
        tool = None
        for t in self.tools:
            if t["name"] == tool_name:
                tool = t
                break

        if not tool:
            return None  # Return None to indicate this tool isn't handled here

        # Execute the human interface tool
        return self._execute_tool(tool, tool_arguments)

    def _execute_tool(self, tool: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a specific human interface tool with given arguments"""
        tool_name = tool["name"]

        if tool_name == "escalate_to_human":
            return self._escalate_to_human(arguments)
        elif tool_name == "request_task_rework":
            return self._request_task_rework(arguments)
        elif tool_name == "restart_task":
            return self._restart_task(arguments)
        elif tool_name == "run_requirements_step":
            # P10 п.7: manual entry into step A — SAME code path, same
            # skipped-reasons and the same shared clarify pool; on
            # too_many_blockers the questions go to the human via the
            # clarify bridge + needs_human_untangle (no separate quota).
            if not self.task_assignment_manager:
                return {"success": False, "error": "task assignment manager unavailable"}
            task_id = arguments.get("task_id", "")
            if not task_id:
                return {"success": False, "error": "task_id required"}
            from ..utils import requirements_step as _rs
            return _rs.run_step_a(self.task_assignment_manager, task_id, manual=True)
        elif tool_name == "cancel_task":
            if not self.task_assignment_manager:
                return {"success": False, "error": "task assignment manager unavailable"}
            task_id = arguments.get("task_id", "")
            if not task_id:
                return {"success": False, "error": "task_id required"}
            return self.task_assignment_manager.cancel_task(task_id)
        elif tool_name == "answer_clarification":
            return self._answer_clarification(arguments)
        elif tool_name == "answer_env_proposal":
            return self._answer_env_proposal(arguments)
        elif tool_name == "get_pending_clarifications":
            return self._get_pending_clarifications(arguments)
        elif tool_name == "clear_deployment_url":
            cursor = self.task_storage.connection.cursor()
            cursor.execute("UPDATE task_registry SET metadata = metadata::jsonb - 'deployment_url' "
                           "WHERE task_id = %s", (arguments.get("task_id", ""),))
            self.task_storage.connection.commit()
            cursor.close()
            return {"success": True}
        elif tool_name == "get_retro_digest":
            return self._get_retro_digest(arguments)
        elif tool_name == "get_pipeline_alerts":
            return self._get_pipeline_alerts()
        elif tool_name == "archive_task":
            from ..utils import task_lifecycle
            return task_lifecycle.archive_task(
                self.task_storage.connection, arguments.get("task_id", ""),
                bool(arguments.get("archived", True)))
        elif tool_name == "delete_task":
            from ..utils import task_lifecycle
            return task_lifecycle.delete_task(
                self.task_storage.connection, arguments.get("task_id", ""),
                arguments.get("confirm", ""))
        elif tool_name == "list_products":
            from ..utils import products
            return {"success": True,
                    "products": products.list_products(self.task_storage.connection)}
        elif tool_name == "list_product_files":
            from ..utils import products
            return products.list_product_files(
                self.task_storage.connection, int(arguments.get("id", 0)))
        elif tool_name == "get_product_file":
            from ..utils import products
            return products.get_product_file(
                self.task_storage.connection, int(arguments.get("id", 0)),
                arguments.get("path", ""))
        elif tool_name == "import_product":
            from ..utils import products
            return products.import_product(
                self.task_storage.connection,
                arguments.get("name", ""), arguments.get("description", ""),
                arguments.get("source_url", ""), arguments.get("seed_task_id", ""),
                readonly=bool(arguments.get("readonly")))
        elif tool_name == "publish_product":
            from ..utils import products
            return products.publish_product(
                self.task_storage.connection, int(arguments.get("id", 0)),
                arguments.get("github_repo", ""),
                bool(arguments.get("private", True)),
                arguments.get("confirm", ""),
                bool(arguments.get("force", False)))
        elif tool_name == "check_upstream":
            from ..utils import products
            return products.check_upstream(
                self.task_storage.connection, int(arguments.get("id", 0)))
        elif tool_name == "pull_upstream":
            from ..utils import products
            return products.pull_upstream(
                self.task_storage.connection, int(arguments.get("id", 0)),
                arguments.get("mode", "ff"), arguments.get("confirm", ""))
        elif tool_name == "rollback_upstream":
            from ..utils import products
            return products.rollback_upstream(
                self.task_storage.connection, int(arguments.get("id", 0)),
                arguments.get("tag", ""))
        elif tool_name == "check_product_consistency":
            from ..utils import products
            return products.check_consistency(
                self.task_storage.connection, int(arguments.get("id", 0)))
        elif tool_name == "migrate_products":
            from ..utils import products
            return products.migrate_products_to_github(
                self.task_storage.connection)
        elif tool_name == "product_env_status":
            from ..utils import products
            return products.env_status(
                self.task_storage.connection, int(arguments.get("id", 0)))
        elif tool_name == "adopt_existing_deployments":
            from ..utils import product_deploy
            try:
                adopted = product_deploy.adopt_existing_deployments(
                    self.task_storage.connection,
                    log_activity=self.task_storage.log_activity)
                return {"success": True, "adopted": adopted}
            except Exception as e:
                return {"success": False, "error": str(e)[:300]}
        elif tool_name == "list_product_runtimes":
            from ..utils import product_deploy
            try:
                return {"success": True, "runtimes":
                        product_deploy.list_product_runtimes(
                            self.task_storage.connection)}
            except Exception as e:
                return {"success": False, "error": str(e)[:300],
                        "runtimes": []}
        elif tool_name == "get_product_runtime":
            from ..utils import product_deploy
            try:
                return product_deploy.get_product_runtime(
                    self.task_storage.connection, int(arguments.get("id", 0)))
            except Exception as e:
                return {"container": None, "status": "none", "url": None,
                        "port": None, "error": str(e)[:300]}
        elif tool_name == "control_product_runtime":
            from ..utils import product_deploy
            try:
                return product_deploy.control_product_runtime(
                    self.task_storage.connection, int(arguments.get("id", 0)),
                    arguments.get("action", ""),
                    force_new_port=bool(arguments.get("force_new_port")))
            except Exception as e:
                return {"success": False, "error": str(e)[:300]}
        elif tool_name == "get_task_titles":
            from ..utils import product_deploy
            return {"titles": product_deploy.task_titles(
                self.task_storage.connection,
                arguments.get("task_ids") or [])}
        elif tool_name == "request_self_fix":
            from ..utils import self_fix
            return self_fix.file_self_fix(
                self.task_storage.connection,
                arguments.get("complaint", ""),
                arguments.get("area", "web-ui-frontend"),
                self.task_assignment_manager,
                log_activity=self.task_assignment_manager._log_activity
                if self.task_assignment_manager else None)
        elif tool_name == "get_selffix_queue":
            from ..utils import self_fix
            return {"success": True, "items": self_fix.list_queue(self.task_storage.connection)}
        elif tool_name == "get_selffix_diff":
            from ..utils import self_fix
            return {"success": True, "diff": self_fix.get_diff(
                self.task_storage.connection, int(arguments.get("id", 0)))}
        elif tool_name == "approve_selffix":
            from ..utils import self_fix
            return self_fix.approve(self.task_storage.connection, int(arguments.get("id", 0)))
        elif tool_name == "reject_selffix":
            from ..utils import self_fix
            return self_fix.reject(self.task_storage.connection, int(arguments.get("id", 0)),
                                   str(arguments.get("reason", "")))
        elif tool_name == "get_deploy_env":
            task = self.task_storage.get_task(arguments.get("task_id", "")) if self.task_storage else None
            md = (task or {}).get("metadata") or {}
            if isinstance(md, str):
                try:
                    md = json.loads(md)
                except Exception:
                    md = {}
            env = md.get("deploy_env")
            return {"success": True, "env": env if isinstance(env, dict) else {}}
        elif tool_name == "get_retro_proposals":
            return self._get_retro_proposals(arguments)
        elif tool_name == "approve_retro_proposal":
            return self._approve_retro_proposal(arguments)
        elif tool_name == "reject_retro_proposal":
            return self._reject_retro_proposal(arguments)

        # For any other tools, return None to indicate this module doesn't handle them
        return None

    def _escalate_to_human(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Escalate decision to human operator"""
        task_id = arguments.get("task_id", "")
        reason = arguments.get("reason", "")
        context = arguments.get("context", {})
        options = arguments.get("options", [])
        
        # Use LLM to prepare escalation
        if self.llm_client:
            result = self._prepare_escalation_with_llm(
                {"id": task_id}, 
                context, 
                options
            )
        else:
            # Fallback implementation
            result = {
                "situation_summary": f"Task {task_id} requires human decision",
                "intervention_reason": reason,
                "decision_options": [
                    {
                        "option": opt,
                        "pros": ["Pros for this option"],
                        "cons": ["Cons for this option"],
                        "impact": "Impact of choosing this option"
                    } for opt in options
                ],
                "context": context,
                "urgency": "medium",
                "recommended_action": options[0] if options else "No options provided"
            }

        # Store escalation in task storage
        if self.task_storage:
            self.task_storage.update_task_status(
                task_id=task_id,
                status="awaiting_human_input",
                result=json.dumps(result)
            )

        return {"result": result}

    def _prepare_escalation_with_llm(self, task: dict, context: dict, options: List[str]):
        """Use LLM to prepare escalation request"""
        prompt = f"""
        You are preparing an escalation request for a human decision-maker. The AI system has encountered a situation requiring human judgment.

        TASK:
        {json.dumps(task, indent=2)}

        CONTEXT:
        {json.dumps(context, indent=2)}

        AVAILABLE OPTIONS:
        {json.dumps(options, indent=2)}

        Please prepare a clear, concise escalation request that includes:
        1. Summary of the situation
        2. Why human intervention is needed
        3. Clear presentation of available options
        4. Potential impacts of each option
        5. Relevant context and background information
        6. Urgency level

        Format as JSON:
        {{
          "situation_summary": "Brief summary of what's happening",
          "intervention_reason": "Why human decision is needed",
          "decision_options": [
            {{
              "option": "Option text",
              "pros": ["advantage1", "advantage2"],
              "cons": ["disadvantage1", "disadvantage2"],
              "impact": "What happens if chosen"
            }}
          ],
          "context": "Relevant background information",
          "urgency": "high|medium|low",
          "recommended_action": "Which option seems best based on AI analysis"
        }}
        """
        
        # Call the LLM with the prompt
        try:
            import requests
            response = requests.post(
                self.llm_client.llm_provider_url,
                json={
                    "model": self.llm_client.llm_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.7
                }
            )
            
            if response.status_code == 200:
                result = response.json()
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    try:
                        return json.loads(content)
                    except json.JSONDecodeError:
                        return {
                            "situation_summary": "Could not parse LLM response",
                            "intervention_reason": "Error in escalation preparation",
                            "decision_options": [],
                            "context": context,
                            "urgency": "medium",
                            "recommended_action": "No recommendation due to error"
                        }
            else:
                return {
                    "situation_summary": "LLM call failed",
                    "intervention_reason": f"LLM call failed: {response.status_code}",
                    "decision_options": [],
                    "context": context,
                    "urgency": "medium",
                    "recommended_action": "No recommendation due to error"
                }
        except Exception as e:
            return {
                "situation_summary": "LLM call failed",
                "intervention_reason": f"LLM call failed: {str(e)}",
                "decision_options": [],
                "context": context,
                "urgency": "medium",
                "recommended_action": "No recommendation due to error"
            }

    def _restart_task(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Restart a failed/stale task from a chosen step (see TaskAssignmentManager.restart_task)."""
        if not self.task_assignment_manager:
            return {"success": False, "error": "task assignment manager unavailable"}
        task_id = arguments.get("task_id", "")
        if not task_id:
            return {"success": False, "error": "task_id required"}
        return self.task_assignment_manager.restart_task(
            task_id, arguments.get("from_step", "auto"))

    def _request_task_rework(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Request rework on a completed task that is not acceptable"""
        task_id = arguments.get("task_id", "")
        issue_description = arguments.get("issue_description", "")
        additional_comments = arguments.get("additional_comments", "")
        priority = arguments.get("priority", "medium")

        # Validate task exists and is in done status
        if self.task_storage:
            task = self.task_storage.get_task(task_id)
            if not task:
                return {
                    "success": False,
                    "error": f"Task not found: {task_id}",
                    "message": "Cannot request rework for non-existent task"
                }

            current_status = task.get("status", "")
            # Allow rework for tasks that have completed (done/failed) or are in revision workflow (needs_revision/rework_in_progress)
            if current_status not in ("done", "failed", "needs_revision", "rework_in_progress"):
                return {
                    "success": False,
                    "error": f"Task is not in a state for rework: {current_status}",
                    "message": f"Can only request rework for tasks with status 'done', 'failed', 'needs_revision', or 'rework_in_progress', current status is '{current_status}'"
                }

        # Prepare rework request
        rework_request = {
            "task_id": task_id,
            "issue_description": issue_description,
            "additional_comments": additional_comments,
            "requested_by": "human_operator",
            "requested_at": datetime.now().isoformat() if hasattr(datetime, 'isoformat') else str(time.time()),
            "priority": priority,
            "status": "pending_review"
        }

        # Store rework request in task metadata
        if self.task_storage:
            try:
                import json
                task = self.task_storage.get_task(task_id)
                if task:
                    existing_meta = {}
                    metadata = task.get("metadata", {}) or {}
                    try:
                        existing_meta = json.loads(metadata) if isinstance(metadata, str) else metadata
                    except:
                        pass

                    # Add rework_request to history
                    rework_history = existing_meta.get("rework_requests", [])
                    if isinstance(rework_history, str):
                        rework_history = json.loads(rework_history)
                    rework_history.append(rework_request)

                    # Update metadata with rework request
                    existing_meta["rework_requests"] = rework_history
                    existing_meta["last_rework_requested_at"] = rework_request["requested_at"]

                    # Update task status to needs_revision
                    self.task_storage.update_task_status_only(
                        task_id=task_id,
                        status="needs_revision",
                        status_reason=f"Rework requested: {issue_description[:100]}...",
                        metadata=existing_meta
                    )
            except Exception as e:
                print(f"Error storing rework request: {e}")
                import traceback
                traceback.print_exc()

        # Trigger rework workflow if task_assignment_manager is available
        if self.task_assignment_manager and task:
            issue_desc_for_workflow = issue_description if issue_description else "Issues found in deployed code"
            self.task_assignment_manager._trigger_rework_workflow(
                task_id=task_id,
                issue_description=issue_desc_for_workflow,
                additional_comments=additional_comments if additional_comments else "",
                priority=priority if priority else "medium"
            )

        return {
            "success": True,
            "message": f"Rework requested for task {task_id}",
            "rework_request": rework_request
        }

    def _answer_clarification(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Record the requestor's answers; the paused pipeline watcher picks
        them up and resumes planning."""
        task_id = arguments.get("task_id", "")
        answers = arguments.get("answers", {}) or {}
        if not self.task_storage:
            return {"success": False, "error": "task storage unavailable"}
        task = self.task_storage.get_task(task_id)
        if not task:
            return {"success": False, "error": f"Task not found: {task_id}"}
        status = str(task.get("status") or "")
        if status in ("cancelled", "failed", "done"):
            # terminal task: an old form re-submitted here must not wake the
            # planner (live bug: a cancelled task got fresh pending questions
            # and re-entered the bell). The web-ui maps terminal -> HTTP 409.
            return {"success": False, "terminal": True,
                    "error": f"задача в терминальном статусе '{status}': "
                             "уточнения не принимаются"}
        md = task.get("metadata", {}) or {}
        if isinstance(md, str):
            try:
                md = json.loads(md)
            except Exception:
                md = {}
        cl = md.get("clarifications") or []
        norm = {str(k).strip().upper().replace(" ", "_"): str(v)
                for k, v in answers.items()}
        env_set = {str(f).strip().upper().replace(" ", "_")
                   for f in (arguments.get("env_fields") or [])}
        secret_set = {str(f).strip().upper().replace(" ", "_")
                      for f in (arguments.get("secret_fields") or [])}
        updated = 0
        overridden = []
        # race arbitration (design v4 п.3/тест 9): the human always wins over
        # a host auto-answer inside the window — an auto-answered item is
        # overwritten and the override is recorded. Pure helper, unit-tested.
        updated, overridden = apply_human_answers(
            cl, norm, env_set, secret_set,
            arguments.get("answered_by", "human_operator"))
        # Prevention, not just auto-answer: if a human answered something this
        # host already had in its environment, whatever asked is buggy. Record it
        # as its own event so the hole gets closed instead of the operator being
        # blamed for answering.
        noisy = sorted({c.get("field") for c in cl
                        if c.get("status") == "answered"
                        and c.get("answered_by") == arguments.get("answered_by",
                                                                  "human_operator")
                        and os.environ.get(c.get("field") or "")})
        if noisy and self.task_assignment_manager:
            try:
                self.task_assignment_manager._log_activity(
                    task_id, "bell_should_not_have_asked", agent="it-lead",
                    detail="человек ответил на то, что уже есть в окружении хоста: "
                           + ", ".join(noisy))
            except Exception:
                pass
        # V3: requestor-marked runtime values flow into deploy_env, which devops
        # merges into the container environment at every deploy (survives
        # contract re-planning). Secrets stay OUT of prompts and git artifacts.
        deploy_env = dict(md.get("deploy_env") or {})
        for c in cl:
            if c.get("status") == "answered" and c.get("in_env"):
                deploy_env[c["field"]] = c["answer"]
        if deploy_env:
            md["deploy_env"] = deploy_env
        md["clarifications"] = cl
        self.task_storage.update_task_status_only(
            task_id=task_id,
            status=task.get("status") or "awaiting_input",
            status_reason=f"{updated} clarification answer(s) recorded",
            metadata=md)
        if self.task_assignment_manager and updated:
            try:
                self.task_assignment_manager._log_activity(
                    task_id, "clarification_answered", agent="human_operator",
                    detail=", ".join(sorted(norm)))
                if overridden:
                    self.task_assignment_manager._log_activity(
                        task_id, "clarification_answer_overridden",
                        agent="human_operator",
                        detail='{"by": "human", "fields": '
                               + json.dumps(overridden) + "} — человеческий ответ "
                               "главнее автоответа хоста")
            except Exception as e:
                print(f"⚠️ clarification_answered log {task_id}: {e}", flush=True)
        pending = [c["field"] for c in cl if c.get("status") == "pending"]
        return {"success": True, "answered": updated, "still_pending": pending}

    def _answer_env_proposal(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Decision on an env_proposal bell page (see utils/env_requirements.py).

        'применить всё' / 'применить, но VAR=другое' writes the PRODUCT_<NAME>_ENV_*
        lines into the host .env (idempotent, .env.bak-<ts> backup) and logs
        env_applied; 'отклонить' only closes the page. Secrets never come
        through the UI: an unresolved key is written by hand by the operator,
        a platform-resolved one is re-read from the platform .env at apply time."""
        task_id = arguments.get("task_id", "")
        answer = str(arguments.get("answer") or "")
        if not self.task_storage or not task_id:
            return {"success": False, "error": "task_id required"}
        task = self.task_storage.get_task(task_id) or {}
        md = task.get("metadata") or {}
        if isinstance(md, str):
            try:
                md = json.loads(md)
            except Exception:
                md = {}
        notes = md.get("notifications") or []
        want = arguments.get("id")
        note = next((n for n in notes if isinstance(n, dict)
                     and n.get("type") == "env_proposal"
                     and (not want or n.get("id") == want)
                     and str(n.get("status", "pending")) == "pending"), None)
        if note is None:
            return {"success": False,
                    "error": f"нет ожидающего env-предложения для задачи {task_id}"}
        product = str(note.get("product") or "")
        if not product:
            return {"success": False, "error": "в предложении нет имени продукта"}
        from ..utils import env_requirements as er
        report = er.apply_env_answer(product, answer, note)
        decision = str(report.get("action") or "noop")
        note["status"] = {"apply": "applied", "reject": "rejected"}.get(decision,
                                                                       "pending")
        note["answer"] = answer
        note["answered_at"] = time.time()
        note["answered_by"] = arguments.get("answered_by", "human_operator")
        md["notifications"] = notes
        try:
            self.task_storage.update_task_status_only(
                task_id=task_id, status=str(task.get("status") or "done"),
                status_reason=f"env_proposal: {note['status']}", metadata=md)
        except Exception as e:
            return {"success": False, "error": f"не удалось сохранить ответ: {e}"}
        added = len(report.get("added") or []) + len(report.get("updated") or [])
        detail = (f"{product}: {added} переменная(й) записано в .env хоста"
                  if decision == "apply" else
                  f"{product}: предложение отклонено оператором"
                  if decision == "reject" else
                  f"{product}: ответ не распознан: '{answer[:60]}'")
        event = "env_applied" if decision == "apply" else "env_proposal_declined"
        try:
            if self.task_assignment_manager:
                self.task_assignment_manager._log_activity(
                    task_id, event, agent=note.get("answered_by", "human_operator"),
                    detail=detail)
            elif self.task_storage:
                self.task_storage.log_activity(task_id, event, "human_operator",
                                               detail)
        except Exception:
            pass
        return {"success": bool(report.get("success", True)), "action": decision,
                "status": note["status"], "product": product,
                "added": report.get("added") or [],
                "updated": report.get("updated") or [],
                "unchanged": report.get("unchanged") or [],
                "backup": report.get("backup"),
                "error": report.get("error")}

    def _get_pending_clarifications(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Flatten pending questions across tasks for the UI bell, plus the
        notify_done pages (metadata.notifications): human-readable 'done'
        notifications with an absolute artifact link, no answer required."""
        out = []
        try:
            cursor = self.task_storage.connection.cursor()
            cursor.execute(
                "SELECT task_id, title, metadata::jsonb FROM task_registry "
                "WHERE metadata::jsonb->'clarifications' IS NOT NULL "
                "OR metadata::jsonb->'notifications' IS NOT NULL "
                "ORDER BY updated_at DESC LIMIT 200")
            rows = cursor.fetchall()
            # commit: release the transaction lock - an idle-in-transaction
            # shared connection blocks retro's ALTER TABLEs
            self.task_storage.connection.commit()
            cursor.close()
        except Exception as e:
            return {"success": False, "error": str(e), "clarifications": [],
                    "notifications": []}
        notes = []
        envs = []
        cutoff = time.time() - 7 * 24 * 3600  # bell shows recent pages, not history
        for tid, title, md in rows:
            if isinstance(md, str):
                try:
                    md = json.loads(md)
                except Exception:
                    continue
            for c in (md or {}).get("clarifications") or []:
                if c.get("status") == "pending":
                    out.append({"task_id": tid, "title": title,
                                "id": c.get("id"), "field": c.get("field"),
                                "question": c.get("question"), "why": c.get("why"),
                                "asked_by": c.get("asked_by"),
                                "image": c.get("image") or "",
                                "asked_at": c.get("asked_at")})
            for n in (md or {}).get("notifications") or []:
                if not isinstance(n, dict):
                    continue
                if n.get("type") == "env_proposal":
                    # a decision page hangs in the bell UNTIL it is answered:
                    # no 7-day cutoff, and the deploy already runs without it
                    if str(n.get("status", "pending")) != "pending":
                        continue
                    envs.append({"task_id": tid, "title": title,
                                 "id": n.get("id"), "type": n.get("type"),
                                 "product": n.get("product"),
                                 "text": n.get("text"), "lines": n.get("lines") or [],
                                 "values": n.get("values") or {},
                                 "options": n.get("options") or [],
                                 "created_at": n.get("created_at")})
                    continue
                if n.get("type") != "notify_done":
                    continue
                if (n.get("created_at") or 0) < cutoff:
                    continue
                notes.append({"task_id": tid, "title": title,
                              "id": n.get("id"), "type": n.get("type"),
                              "text": n.get("text"), "url": n.get("url"),
                              "filename": n.get("filename"),
                              "size": n.get("size"),
                              "created_at": n.get("created_at")})
        notes.sort(key=lambda n: n.get("created_at") or 0, reverse=True)
        envs.sort(key=lambda n: n.get("created_at") or 0, reverse=True)
        return {"success": True, "clarifications": out, "notifications": notes[:20],
                "env_proposals": envs[:20]}

    def _get_pipeline_alerts(self) -> Dict[str, Any]:
        """Recent incident events from task activity logs (48h window)."""
        events = ("rework_rejected", "selffix_failed", "selffix_no_diff",
                  "clarification_timeout", "git_url_recovered", "selffix_error")
        try:
            cur = self.task_storage.connection.cursor()
            cur.execute(
                "SELECT task_id, e->>'event', e->>'detail', (e->>'ts')::numeric::bigint "
                "FROM task_registry, jsonb_array_elements(COALESCE(activity,'[]'::jsonb)) e "
                "WHERE e->>'event' = ANY(%s) "
                "AND COALESCE(e->>'ts','') ~ '^[0-9]+(\\.[0-9]+)?$' "
                "AND (e->>'ts')::numeric > EXTRACT(EPOCH FROM now() - interval '48 hours') "
                "ORDER BY (e->>'ts')::numeric DESC LIMIT 20", (list(events),))
            rows = [{"task_id": r[0], "event": r[1], "detail": (r[2] or "")[:150],
                     "ts": int(r[3])} for r in cur.fetchall()]
            self.task_storage.connection.commit()
            cur.close()
            return {"success": True, "alerts": rows}
        except Exception as e:
            try:
                self.task_storage.connection.rollback()
            except Exception:
                pass
            return {"success": True, "alerts": [], "note": str(e)[:120]}

    def _get_retro_digest(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Latest nightly health snapshot written by retro/observer.py."""
        try:
            cursor = self.task_storage.connection.cursor()
            cursor.execute("SELECT EXTRACT(EPOCH FROM ts), digest, metrics::text "
                           "FROM retro_reports ORDER BY ts DESC LIMIT 1")
            row = cursor.fetchone()
            self.task_storage.connection.commit()
            cursor.close()
        except Exception as e:
            return {"success": False, "error": str(e)}
        if not row:
            return {"success": True, "digest": None}
        try:
            metrics = json.loads(row[2]) if row[2] else {}
        except Exception:
            metrics = {}
        return {"success": True, "ts": float(row[0]), "digest": row[1], "metrics": metrics}

    def _get_retro_proposals(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            cursor = self.task_storage.connection.cursor()
            cursor.execute(
                "SELECT id, EXTRACT(EPOCH FROM ts), title, problem, change_type, risk, "
                "patch_text, rationale, expected_effect, status "
                "FROM retro_proposals "
                "WHERE status = 'proposed' OR ts > now() - interval '3 days' "
                "ORDER BY id DESC LIMIT 20")
            rows = cursor.fetchall()
            self.task_storage.connection.commit()
            cursor.close()
        except Exception as e:
            return {"success": True, "proposals": [], "note": str(e)[:120]}
        out = [{"id": r[0], "ts": float(r[1]), "title": r[2], "problem": r[3],
                "change_type": r[4], "risk": r[5], "patch_text": r[6],
                "rationale": r[7], "expected_effect": r[8], "status": r[9]}
               for r in rows]
        return {"success": True, "proposals": out}

    def _approve_retro_proposal(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import sys as _sys
            BASE_DIR = (os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3]))
            if BASE_DIR + "/retro" not in _sys.path:
                _sys.path.insert(0, BASE_DIR + "/retro")
            from applier import apply_proposal
            return apply_proposal(int(arguments.get("id", 0)),
                                  manager=self.task_assignment_manager)
        except Exception as e:
            return {"success": False, "error": str(e)[:200]}

    def _reject_retro_proposal(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import sys as _sys
            BASE_DIR = (os.environ.get("BASE_DIR") or str(Path(__file__).resolve().parents[3]))
            if BASE_DIR + "/retro" not in _sys.path:
                _sys.path.insert(0, BASE_DIR + "/retro")
            from applier import reject_proposal
            return reject_proposal(int(arguments.get("id", 0)),
                                   str(arguments.get("reason", "")))
        except Exception as e:
            return {"success": False, "error": str(e)[:200]}