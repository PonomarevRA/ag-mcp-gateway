"""Round-trip upstream descriptors and batch calls through a real Gateway stdio bridge."""

import asyncio
import json
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from gateway.http_app import create_app
from gateway.module_registry import ModuleRegistry
from gateway.policy_settings import ToolPolicySettings
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry


@asynccontextmanager
async def gateway(tmp_path):
    """Bind an ephemeral authenticated loopback server and isolate all profiles and journal data."""
    backend = Path(__file__).with_name("tasks_stdio_backend.py")
    config = {
        "name": "pilot", "access_token_env": "PILOT_TOKEN", "management_bridge": True,
        "modules_enabled": True, "agent_discovery": True, "agent_optimizations": True,
        "tasks_workflows": True, "module_chain_tools": ["ag-tasks.tasks_get", "ag-tasks.bad"],
        "denied": ["ag-tasks.hidden"],
        "backends": {"ag-tasks": {"transport": "stdio", "command": sys.executable, "args": ["-B", str(backend)]}},
    }
    (tmp_path / "pilot.json").write_text(json.dumps(config), encoding="utf-8")
    router = Router(Profile.model_validate(config), Telemetry(Journal(tmp_path / "logs", 65536)))
    router.modules = ModuleRegistry(router, tmp_path / "modules.json")
    token = secrets.token_hex(32)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = create_app(router, port, token, settings=ToolPolicySettings(router, tmp_path / "policy.json"))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if running.done():
                        raise RuntimeError("Gateway startup failed") from running.exception()
                    await asyncio.sleep(.01)
            yield port, token, router
        finally:
            server.should_exit = True
            await running


@asynccontextmanager
async def bridge(tmp_path, port, token, *scope):
    """Start the actual user-facing CLI in aggregate or backend scope."""
    args = ["-B", "-m", "gateway", "--profiles", str(tmp_path), "--state", str(tmp_path / "state"),
            "--profile", "pilot", "--port", str(port), "stdio", *scope]
    params = StdioServerParameters(command=sys.executable, args=args, env={"PILOT_TOKEN": token})
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()
        yield client


async def verify_annotations(client, prefix):
    """Verify explicitly false, absent, malformed and extended hints without revealing hidden tools."""
    page = await client.list_tools()
    tools = {tool.name: tool for tool in page.tools}
    assert prefix + "hidden" not in tools
    assert tools[prefix + "write"].annotations.readOnlyHint is False
    assert tools[prefix + "unknown"].annotations is None
    assert tools[prefix + "bad"].annotations.model_dump(exclude_none=True) == {"openWorldHint": False}
    assert tools[prefix + "tasks_get"].annotations.model_dump(exclude_none=True) == {
        "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False,
        "idempotentHint": True, "title": "Read", "extraHint": {"version": 1},
    }
    return tools


async def verify_projected_reads(client, schema, run, args):
    """
    Check the discovered field schema and both projection modes through the stdio client.

    The synthetic backend returns a compact key and deliberately lacks status. Reuse
    the same run command and batch arguments to check missing values and hidden errors.
    """
    fields = schema["properties"]["fields"]
    assert fields["type"] == "array" and fields["uniqueItems"] is True
    assert fields["minItems"] == 1 and fields["maxItems"] == 5
    assert fields["items"]["enum"] == ["key", "status", "definitionRevision", "resultGeneration", "intendedRole"]
    assert "fields" not in schema["required"]
    data = {**args["data"], "fields": ["key"]}
    success = {"issue_id": "A-1", "ok": True, "result": {"key": "A-1"}}
    failure = {"issue_id": "missing", "ok": False, "error": "read_failed"}
    expected = {"items": [success, failure, success]}
    for structured_only in (False, True):
        request = {**args, "data": {**data, "structured_only": structured_only}}
        reply = await client.call_tool(run, request)
        assert not reply.isError and "private details" not in reply.model_dump_json()
        assert reply.structuredContent == {"result": expected}
        if structured_only:
            assert reply.content == []
        else:
            assert json.loads(reply.content[0].text) == expected
    missing = await client.call_tool(run, {**args, "data": {**data, "fields": ["status"]}})
    invalid = {"issue_id": "A-1", "ok": False, "error": "invalid_handoff"}
    assert missing.structuredContent["result"]["items"] == [invalid, failure, invalid]
    rejected = await client.call_tool(run, {**args, "data": {**data, "fields": ["key", "key"]}})
    assert rejected.isError


def test_stdio_tasks_discovery_and_execution(tmp_path):
    """Test both stdio boundaries, MCP transport, aggregate discovery, execution and isolation."""
    async def exercise():
        """Use one protected profile with two separate clients."""
        batch = "tasks_get_many"
        search, run = "gateway_optimizations_search", "gateway_optimization_run"
        args = {"name": batch, "data": {"issue_ids": ["A-1", "missing", "A-1"]}}
        async with gateway(tmp_path) as (port, token, router):
            async with bridge(tmp_path, port, token) as client:
                tools = await verify_annotations(client, "ag-tasks.")
                assert batch in tools["ag-tasks.tasks_get"].description
                assert not router.allows_module_read("ag-tasks.bad")
                reply = await client.call_tool(search, {"query": batch})
                assert [tool["name"] for tool in reply.structuredContent["modules"]] == [batch]
                result = await client.call_tool(run, args)
                assert not result.isError and "private details" not in result.model_dump_json()
                items = result.structuredContent["result"]["items"]
                assert items[0] == items[2]
                assert items[0]["ok"] and items[0]["result"]["omitted"] == ["evidence"]
                assert items[1] == {"issue_id": "missing", "ok": False, "error": "read_failed"}
                assert json.loads(result.content[0].text) == {"items": items}
                compact_args = {"name": batch, "data": {**args["data"], "structured_only": True}}
                compact = await client.call_tool(run, compact_args)
                assert not compact.isError and compact.content == []
                assert compact.structuredContent == result.structuredContent
                assert len(compact.model_dump_json().encode()) < len(result.model_dump_json().encode())
                await verify_projected_reads(client, reply.structuredContent["modules"][0]["inputSchema"], run, args)
                assert (await client.call_tool(batch, args["data"])).isError
            async with bridge(tmp_path, port, token, "--backend", "ag-tasks") as client:
                tools = await verify_annotations(client, "")
                assert not {batch, run, search}.intersection(tools)
                assert (await client.call_tool(run, args)).isError

    asyncio.run(exercise())
