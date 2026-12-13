"""Audit aggregate agent commands without storing inputs, results or raw identifiers."""

import asyncio
import json
from time import monotonic
from uuid import uuid4

from .bridge_errors import tool_error
from .session_context import TASK_META, session_attribution, task_tag
from .telemetry import DIAGNOSTIC_META
from .trace_context import TraceContext


def encoded_size(value) -> int:
    """Count UTF-8 bytes of the structured application data, excluding MCP envelopes."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def projection_savings(command: str, arguments: dict, result: dict) -> int | None:
    """Read only the action's measured projection delta, never estimate hook savings."""
    value = result.get("result")
    if arguments.get("full") or not isinstance(value, dict):
        return None
    if command == "atlas_checkout_search_describe":
        value = value.get("description")
    elif command not in ("atlas_checkout_describe", "atlas_checkout_health", "atlas_checkout_health_compare"):
        return None
    stats = value.get("gatewayProjection") if isinstance(value, dict) else None
    count = stats.get("savedBytes") if isinstance(stats, dict) else None
    return count if type(count) is int and count >= 0 else None


async def audited(router, command, kind, arguments, metadata, version, dispatch):
    """Emit one terminal event for discovery or a built-in action, even on cancellation."""
    start = monotonic()
    metadata = metadata or {}
    operation = uuid4().hex if kind == "workflow" else None
    outcome = "error"
    session = task = saved = None
    output = size = 0
    trace = TraceContext.from_metadata(metadata)
    try:
        try:
            _, session = session_attribution(metadata)
            if TASK_META in metadata:
                task = task_tag(metadata[TASK_META])
            size = encoded_size(arguments)
        except (ValueError, RecursionError, TypeError):
            return tool_error("Invalid optimization request")
        reply = await dispatch(operation)
        if not reply.isError:
            result = reply.structuredContent or {}
            output = encoded_size(result)
            if operation:
                saved = projection_savings(command, arguments, result)
            outcome = "ok"
        return reply
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        router.telemetry.completed(
            command, outcome, (monotonic() - start) * 1000, False, size, output,
            session_tag=session, task_tag=task, trace_id=trace.trace_id if trace else None,
            operation_id=operation, module_step=operation is not None, optimization=kind,
            diagnostic=metadata.get(DIAGNOSTIC_META) is True,
            projection_saved_bytes=saved, catalog_version=version,
        )
