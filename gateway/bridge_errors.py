"""Normalize legacy first-party bridge failures before recording tool outcomes."""

import json

from mcp import types


# These Design tools predate the design_ naming convention.
_DESIGN_EXTRAS = frozenset({
    "apply_composition_patch", "check_composition", "check_golden_canon", "check_layout_grids",
    "compare_compositions", "compare_ui_maps", "composition_report", "configure_layout_grids",
    "evaluate_ui_map", "import_ui_snapshot", "inspect_composition", "inspect_layout_grids",
    "prepare_composition", "qualify_composition", "ui_map", "ui_node", "undo_composition",
})
_UNAVAILABLE = {"ag-design": "design_unavailable", "ag-observer": "observer_unavailable"}


def _unique_fields(pairs):
    """Reject ambiguous text envelopes rather than guessing which field a consumer reads."""
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate response field")
        fields[key] = value
    return fields


def bridge_payload(result: types.CallToolResult, *, text_limit: int = 512):
    """Prefer structured MCP data and only decode a short, single text fallback."""
    if result.structuredContent is not None:
        return result.structuredContent
    if len(result.content) != 1:
        return None
    item = result.content[0]
    if not isinstance(item, types.TextContent) or len(item.text) > text_limit:
        return None
    try:
        return json.loads(item.text, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None


def normalize_bridge_result(name: str, result: types.CallToolResult) -> types.CallToolResult:
    """Promote only exact legacy unavailability envelopes from their configured AG route.

    Current servers already signal failures. Keep all user payloads, content and metadata
    intact, including ordinary documents containing an error field alongside other data.
    """
    if result.isError:
        return result
    backend, _, tool = name.partition(".")
    code = _UNAVAILABLE.get(backend)
    if code is None:
        return result
    legacy_name = backend == "ag-design" and tool in _DESIGN_EXTRAS
    if not legacy_name and not tool.startswith(backend.removeprefix("ag-") + "_"):
        return result
    payload = bridge_payload(result)
    if not isinstance(payload, dict) or payload.keys() != {"error"}:
        return result
    error = payload["error"]
    if not isinstance(error, dict) or error.get("code") != code:
        return result
    if backend == "ag-observer" and error.keys() == {"code", "httpStatus"}:
        status = error["httpStatus"]
        if type(status) is not int or not 100 <= status <= 599:
            return result
    elif error.keys() != {"code"}:
        return result
    return result.model_copy(update={"isError": True})


def tool_error(message: str, *, details: dict | None = None) -> types.CallToolResult:
    """Return an MCP tool failure carrying the supplied safe client-facing message."""
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)],
                                structuredContent=details, isError=True)
