"""Validation shared by pipeline, session admission and MCP dispatch."""

import json
import re


# Tools that act on OTHER agents, merges, workflows or shared rules. Non-spawning worker roles
# have `can_spawn: []`, so they have nobody to manage: every schema here was pure harness tax
# (tool definitions resent on each request) and an invitation to act outside their task.
_ORCHESTRATOR_ONLY_TOOLS = frozenset({
    "workflow_run", "complete_task",
    "list_orchestrators", "spawn_worker", "retry_initial_delivery", "change_worker_model",
    "compact_worker", "merge_worker", "resolve_merge_operation", "switch_worker_branch",
    "set_worker_owned_dirs", "bind_worker_task", "kill_worker", "stop_worker",
    "update_worker_description", "notify_user",
    "temp_rule_set", "temp_rule_update", "temp_rule_remove", "restart_orchestra",
})


NARROW_TOOL_ROLES = frozenset({"reader", "reviewer"})
WORKFLOW_ROLES = frozenset({"orchestrator", "sub-orchestrator", "full-cycle"})
NON_SPAWNING_WORKER_ROLES = frozenset({"worker", "specialist", "implementer", "reducer"})


def validate_workflow_source(workflow: str, script: str, script_path: str) -> None:
    if workflow and workflow != "council":
        raise ValueError("unknown workflow, expected council")
    sources = [value for value in (workflow, script, script_path) if value]
    if len(sources) != 1 or not sources[0].strip():
        raise ValueError("supply exactly one of workflow, script or script_path")


def role_tool_names(names: set[str], role: str) -> set[str]:
    """Schema profiles reduce irrelevant management tools; policy still owns access.

    Unknown/custom roles keep their complete configured tools. Explicit disabled_tools
    and access_mode are applied independently and always take precedence.
    """
    if role in NARROW_TOOL_ROLES:
        return names & {"read", "read_image", "grep", "glob", "read_tool_result_page", "read_log_result_page",
                        "get_worker_logs", "search_logs", "get_log_context",
                        "get_worker_info", "task_get", "task_list", "send_message",
                        "skill_search", "skill_get"}
    if role in NON_SPAWNING_WORKER_ROLES:
        return names - _ORCHESTRATOR_ONLY_TOOLS
    return set(names)


def parse_disabled_tools(value) -> list[str]:
    """Accept exact, unqualified Orchestra tool names; reject malformed policy."""
    if isinstance(value, str):
        value = json.loads(value or "[]")
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name)
        for name in value
    ):
        raise ValueError("disabled_tools must be a list of exact Orchestra tool names")
    return sorted(set(value))
