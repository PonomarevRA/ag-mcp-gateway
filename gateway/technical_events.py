"""Build technical events exclusively from gateway-owned diagnostic metadata."""

import json
import logging
import re
from datetime import datetime, timezone

from .connection_diagnostics import FAILURE_LABELS
from .technical_journal import APPLICATION, EVENT_SCHEMA

_LOG = logging.getLogger("gateway")
_ATLAS_POSITION_TOOLS = {"get_position_dependencies", "get_checkout_position_dependencies"}
_OPAQUE_HEX = re.compile(r"[0-9a-f]{32,64}", re.IGNORECASE)
_GIT_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)
_SOURCE_STATUSES = {"match", "changed", "missing", "unknown"}
_RETRY_REASONS = ("stale_snapshot", "duplicate_delivery")
CALL_ERRORS = {
    "invalid_session": "Invalid gateway session context.",
    "policy_denied": "Tool is disabled by gateway policy.",
    "unknown_tool": "Tool is unavailable in the catalog.",
    "read_only_required": "Module step requires a read-only tool.",
    "hooks_disabled": "Hook sessions are disabled.",
    "invalid_session_mapping": "Configured upstream session mapping is invalid.",
    "request_hook_failed": "Request hook failed.",
    "response_hook_failed": "Response hook failed after the upstream call.",
    "invalid_arguments": "Tool arguments are invalid.",
    "connection_changed": "Upstream connection changed before dispatch.",
    "upstream_timeout": "Upstream call timed out.",
    "upstream_transport": "Upstream transport failed.",
    "invalid_upstream_output": "Upstream tool output failed schema validation.",
    "upstream_tool_error": "Upstream returned a tool error.",
    "internal_error": "Gateway tool processing failed.",
}


class TechnicalEvents:
    """Write a safe event stream independent of request bodies and the call journal."""

    def __init__(self, journal, profile: str):
        """Bind all emitted events to the selected gateway profile."""
        self.journal = journal
        self.profile = profile

    def emit(self, level: str, category: str, name: str, message: str, *,
             trace_id=None, session_tag=None, task_tag=None, operation_id=None, **properties):
        """Record a fixed gateway message and explicitly supplied metadata."""
        event = {
            "schemaVersion": EVENT_SCHEMA, "application": APPLICATION,
            "occurredAt": datetime.now(timezone.utc).isoformat(),
            "level": level, "category": f"gateway.{category}", "eventName": name,
            "messageTemplate": message, "message": message, "exception": None,
            "traceId": trace_id, "sessionId": session_tag,
            "spanId": None, "operationId": operation_id, "taskId": task_tag,
            "properties": {"profile": self.profile, **properties},
        }
        self.journal.emit(event)
        _LOG.log(logging.WARNING if level == "WARN" else getattr(logging, level),
                 "%s %s %s", name, message, event["properties"])

    def module_run(self, module_id: str, revision: int, data: dict, outcome: str, *,
                   operation_id: str, trace_id=None, session_tag=None, task_tag=None):
        """Record a module attempt without persisting its inputs or results."""
        properties = {"moduleId": module_id, "moduleRevision": revision, "outcome": outcome}
        if isinstance(data, dict):
            head = data.get("prHead")
            if isinstance(head, str) and _GIT_HEAD.fullmatch(head):
                properties["prHead"] = head.lower()
            previous = data.get("previousOperationId")
            reason = data.get("retryReason")
            if isinstance(previous, str) and _OPAQUE_HEX.fullmatch(previous) and reason in _RETRY_REASONS:
                properties.update(previousOperationId=previous.lower(), declaredRetryReason=reason)
        name = "module.started" if outcome == "started" else "module.finished"
        self.emit("INFO", "workflow", name, "Gateway module execution state.",
                  operation_id=operation_id, trace_id=trace_id, session_tag=session_tag,
                  task_tag=task_tag, **properties)

    def atlas_position(self, tool: str, arguments: dict, result, *,
                       operation_id=None, trace_id=None, session_tag=None, task_tag=None):
        """Expose only allowlisted provenance from successful Atlas position tool responses."""
        if tool.partition(".")[2] not in _ATLAS_POSITION_TOOLS or result.isError:
            return
        payload = result.structuredContent
        if payload is None and len(result.content) == 1:
            raw = getattr(result.content[0], "text", None)
            if isinstance(raw, str) and len(raw) <= 262_144:
                try:
                    payload = json.loads(raw)
                except (ValueError, RecursionError):
                    return
        if not isinstance(payload, dict):
            return
        status = payload.get("status")
        if status not in ("resolved", "unknown", "ambiguous"):
            return
        provenance = payload.get("dependencyFreshness")
        if not isinstance(provenance, dict):
            provenance = payload.get("sourceProvenance")
        freshness = provenance.get("status") if isinstance(provenance, dict) else None
        if not isinstance(freshness, str) or freshness not in _SOURCE_STATUSES:
            freshness = "unknown"
        properties = {"tool": tool, "positionStatus": status, "sourceStatus": freshness}
        snapshot = payload.get("snapshotId", arguments.get("snapshotId"))
        if isinstance(snapshot, str) and _OPAQUE_HEX.fullmatch(snapshot):
            properties["snapshotId"] = snapshot.lower()
        self.emit("INFO", "workflow", "atlas.position", "Atlas position evidence checked.",
                  operation_id=operation_id, trace_id=trace_id, session_tag=session_tag,
                  task_tag=task_tag, **properties)

    def connection(self, backend: str, status: str, *, replacement: bool = False):
        """Describe a connection transition or replacement with a classified reason."""
        ready = status == "ready"
        code = status if status in FAILURE_LABELS or ready else "connection-failed"
        name = "backend.replacement" if replacement else "backend.connection"
        message = "MCP connection is ready." if ready else "MCP connection is unavailable."
        self.emit("INFO" if ready else "ERROR", "connection", name, message,
                  backend=backend, status=code)

    def call_error(self, tool: str, outcome: str, code: str, duration: float,
                   trace_id: str | None, session_tag: str | None, *, joined: bool,
                   operation_id=None, task_tag=None):
        """Log a classified failure without exposing upstream-supplied error text."""
        if code not in CALL_ERRORS:
            code = "internal_error"
        backend = tool.partition(".")[0] if "." in tool else None
        level = "WARN" if outcome in {"unknown", "denied"} else "ERROR"
        self.emit(level, "call", "tool.rejected" if level == "WARN" else "tool.failed", CALL_ERRORS[code],
                  trace_id=trace_id, session_tag=session_tag, operation_id=operation_id, task_tag=task_tag,
                  tool=tool, backend=backend,
                  outcome=outcome, errorCode=code, durationMs=duration, joined=joined)
