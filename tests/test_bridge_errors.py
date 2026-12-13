"""Exercise legacy bridge normalization at the real router and telemetry boundary."""

import asyncio
import json

import pytest
from mcp import types

from gateway.bridge_errors import normalize_bridge_result
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.telemetry import Journal, Telemetry


def text_result(text):
    """Build the single text block emitted by older MCP servers."""
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


@pytest.mark.parametrize("backend,tool,error", [
    ("ag-design", "design_status", {"code": "design_unavailable"}),
    ("ag-design", "check_composition", {"code": "design_unavailable"}),
    ("ag-observer", "observer_metrics", {"code": "observer_unavailable"}),
    ("ag-observer", "observer_metrics", {"code": "observer_unavailable", "httpStatus": 503}),
])
@pytest.mark.parametrize("structured", [False, True])
def test_unavailable_is_a_failure_for_each_joined_client(tmp_path, backend, tool, error, structured):
    """Shared calls must skip success hooks and retain the original envelope without mutation."""
    name = f"{backend}.{tool}"
    profile = Profile.model_validate({"name": "fixture", "backends": {
        backend: {"transport": "stdio", "command": "unused"},
    }, "singleflight": [name]})
    router = Router(profile, Telemetry(Journal(tmp_path, 65536)))
    body = {"error": error}
    original = text_result(json.dumps(body, indent=2))
    if structured:
        original.structuredContent = body

    class Bridge:
        """Supply one shared response to concurrent clients."""

        async def call_tool(self, name, arguments, meta):
            """Yield so the second caller joins before the first completes."""
            await asyncio.sleep(0)
            return original

    router.routes[name] = Route(types.Tool(name=tool, inputSchema={}), Bridge())

    async def concurrent_calls():
        """Exercise the normal singleflight dispatch path."""
        return await asyncio.gather(router.call(name, {}), router.call(name, {}))

    for reply in asyncio.run(concurrent_calls()):
        assert reply.isError
        assert reply.content == original.content
        assert reply.structuredContent == original.structuredContent
    assert not original.isError
    assert router.telemetry.total.upstream == 1
    assert router.telemetry.total.errors == 2
    records = (tmp_path / "calls.0.jsonl").read_text().splitlines()
    assert len(records) == 2
    for line in records:
        event = json.loads(line)
        assert event["outcome"] == "error"
        assert event["error_code"] == "upstream_tool_error"
        assert error["code"] not in line


def test_foreign_payloads_and_existing_errors_are_untouched():
    """Only unambiguous legacy responses of the owning service are eligible."""
    name = "ag-design.design_status"
    failure = '{"error":{"code":"design_unavailable"}}'
    original = text_result(failure)
    for route in ["other.design_status", "ag-observer.observer_metrics", "ag-design.custom"]:
        assert normalize_bridge_result(route, original) is original
    for text in ['{}', 'null', 'broken', ' ' * 513 + failure,
                 '{"error":{"code":"design_unavailable","code":"design_unavailable"}}',
                 '{"error":{"code":"design_unavailable","detail":"other"}}',
                 '{"error":{"code":"design_unavailable"},"data":1}']:
        result = text_result(text)
        assert normalize_bridge_result(name, result) is result
    original.structuredContent = {"document": {"error": {"code": "design_unavailable"}}}
    assert normalize_bridge_result(name, original) is original
    original.isError = True
    assert normalize_bridge_result(name, original) is original
