"""Read ordered compact AG Tasks handoffs through the active profile's normal MCP route."""

import asyncio
from typing import Annotated, Literal, get_args

from mcp import types
from pydantic import Field, StringConstraints, ValidationError, field_validator

from .bridge_errors import bridge_payload, tool_error
from .module_data import ModuleError, bounded_json
from .module_registry import Contract
from .module_runtime import check_schema

_GET = "ag-tasks.tasks_get"
_BATCH = "tasks_get_many"
_BYTES = 3072
TASKS_ACTIONS = {_BATCH: (_GET,)}

IssueId = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
TaskField = Literal["key", "status", "definitionRevision", "resultGeneration", "intendedRole"]


class TaskBatch(Contract):
    """Read 1–8 AG Tasks by ID or current key. Check each item's ok and, for full handoffs, result.omitted."""

    issue_ids: list[IssueId] = Field(min_length=1, max_length=8, strict=True)
    # Only omission selects the full compact handoff. An explicit empty list is invalid.
    fields: list[TaskField] = Field(
        default_factory=list, min_length=1, max_length=len(get_args(TaskField)), strict=True,
        json_schema_extra={"uniqueItems": True},
        description="Return only these fields in each successful result. Omit for the full compact handoff.",
    )
    structured_only: bool = Field(False, strict=True, description=(
        "Omit the text copy only if this client reads structuredContent.result.items directly."
    ))

    @field_validator("fields")
    @classmethod
    def unique_fields(cls, fields: list[TaskField]) -> list[TaskField]:
        """
        Preserve the requested field order and raise ValueError on duplicate names.
        """
        if len(set(fields)) != len(fields):
            raise ValueError("Duplicate task field")
        return fields


_DESCRIPTOR = types.Tool(name=_BATCH, description=TaskBatch.__doc__, inputSchema=TaskBatch.model_json_schema(),
                         annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=True))


def _allowed(router) -> bool:
    """Require the configured live read and an upstream catalog advertising compact mode."""
    route = router.routes.get(_GET)
    if not router.profile.tasks_workflows or route is None or not router.allows_module_read(_GET):
        return False
    if route.worker is not None and not route.worker.live:
        return False
    fields = route.tool.inputSchema.get("properties")
    return isinstance(fields, dict) and {"issue_id", "compact", "max_bytes"} <= fields.keys()


def tasks_tools(router) -> tuple[types.Tool, ...]:
    """Expose the batch schema in aggregate optimization discovery while the target is eligible."""
    return (_DESCRIPTOR.model_copy(deep=True),) if _allowed(router) else ()


def _failure(issue_id: str, error: str) -> dict:
    """Report a stable per-item code without embedding upstream errors or partial payloads."""
    return {"issue_id": issue_id, "ok": False, "error": error}


def _valid_handoff(packet: dict) -> bool:
    """Require a successful compact packet with both identities and explicit omission markers."""
    if packet.get("contract") != "ag-tasks-handoff/v1" or "error" in packet:
        return False
    for field in ("id", "key"):
        value = packet.get(field)
        if not isinstance(value, str) or not value.strip():
            return False
    omitted = packet.get("omitted")
    return isinstance(omitted, list) and all(isinstance(name, str) for name in omitted)


def _project(packet: dict, fields: list[TaskField]) -> dict | None:
    """
    Select fields from a validated handoff or return None for a missing or malformed value.

    Only explicitly requested scalars may leave this step. A field marked as omitted
    cannot be trusted even if the packet also contains a value for it.
    """
    result = {}
    for field in fields:
        if field in packet["omitted"]:
            return None
        value = packet.get(field)
        if field in ("definitionRevision", "resultGeneration"):
            # In Python booleans are integers, but they are not valid revision counters.
            if type(value) is not int or value < 0:
                return None
        elif not isinstance(value, str) or not value.strip():
            return None
        result[field] = value
    return result


async def _read(router, issue_id: str, metadata, operation_id: str, fields: list[TaskField]) -> dict:
    """
    Read issue_id through the audited router with the caller's metadata and operation_id.

    Validate the entire compact handoff before selecting fields. Empty fields keep the
    handoff intact. Return an ordered batch item with a safe error code on rejection.
    """
    if not _allowed(router):
        return _failure(issue_id, "unavailable")
    args = {"issue_id": issue_id, "compact": True, "max_bytes": _BYTES}
    try:
        check_schema(args, router.routes[_GET].tool.inputSchema, router.schema_checks)
    except ModuleError:
        return _failure(issue_id, "incompatible_schema")
    reply = await router.call(_GET, args, metadata=metadata, require_read_only=True,
                              fixed_arguments=True, operation_id=operation_id)
    if reply.isError:
        return _failure(issue_id, "read_failed")
    # FastMCP can wrap the compact JSON in a single indented text block.
    packet = bridge_payload(reply, text_limit=8 * _BYTES)
    try:
        # Reserve three levels for items[index].result so a deeply nested row fails alone.
        bounded_json(packet, _BYTES, node_limit=1024, depth_limit=29)
    except ModuleError:
        return _failure(issue_id, "invalid_handoff")
    if not isinstance(packet, dict) or not _valid_handoff(packet):
        return _failure(issue_id, "invalid_handoff")
    if issue_id not in (packet["id"], packet["key"]):
        return _failure(issue_id, "identity_mismatch")
    if fields:
        packet = _project(packet, fields)
        if packet is None:
            return _failure(issue_id, "invalid_handoff")
    return {"issue_id": issue_id, "ok": True, "result": packet}


async def run_tasks(router, name: str, data: dict, metadata: dict | None, operation_id: str) -> types.CallToolResult:
    """
    Validate the workflow name and all data before sequential reads through router.

    Forward metadata and operation_id to each read under one deadline. Return ordered
    items with duplicates and individual failures. Caller cancellation propagates.
    """
    if name != _BATCH or not _allowed(router):
        return tool_error("Tasks optimization unavailable")
    try:
        bounded_json(data, 2048)
        request = TaskBatch.model_validate(data)
    except (ValidationError, ModuleError):
        return tool_error("Invalid Tasks optimization arguments")
    items = []
    try:
        async with asyncio.timeout(min(60, router.profile.timeout_seconds)):
            for issue_id in request.issue_ids:
                items.append(await _read(router, issue_id, metadata, operation_id, request.fields))
    except TimeoutError:
        for issue_id in request.issue_ids[len(items):]:
            items.append(_failure(issue_id, "timeout"))
    result = {"items": items}
    try:
        output = bounded_json(result, 32 * 1024)
    except ModuleError:
        return tool_error("Tasks batch exceeds response limits")
    # Text-only clients need the entire JSON fallback unless the caller explicitly opts out.
    content = [] if request.structured_only else [types.TextContent(type="text", text=output.decode())]
    return types.CallToolResult(content=content, structuredContent={"result": result})
