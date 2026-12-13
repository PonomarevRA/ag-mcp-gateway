"""Exercise agent-safe optimization discovery and published calls through the aggregate MCP."""

import asyncio
import json
from contextlib import contextmanager

import pytest
from mcp import types
from starlette.testclient import TestClient

from gateway.http_app import create_app
from gateway.module_registry import Bind, ModuleRegistry, Publish, Save
from gateway.policy_settings import ToolPolicySettings
from gateway.profile import Profile
from gateway.router import Router
from gateway.session_context import TASK_META, task_tag
from gateway.telemetry import Journal, Telemetry

SEARCH = "gateway_optimizations_search"
RUN = "gateway_optimization_run"
SUGGEST = "gateway_chains_suggest"
AGGREGATE = "/mcp/pilot"
SCOPED = "/mcp/pilot/demo"
ADMIN = "/manage/pilot"
HEADERS = {"Authorization": "Bearer pilot-token", "Accept": "application/json, text/event-stream"}


def profile(**options):
    """Build a protected profile with one denied route and a non-read-only target."""
    defaults = {
        "name": "pilot", "access_token_env": "PILOT_TOKEN", "management_bridge": True,
        "modules_enabled": True, "agent_discovery": True, "agent_optimizations": True,
        "module_chain_tools": ["demo.read", "demo.second", "demo.hidden", "demo.write"],
        "chain_suggestions": True, "denied": ["demo.hidden"], "singleflight": ["demo.read"],
        "backends": {"demo": {"transport": "stdio", "command": "fixture"}},
    }
    return Profile.model_validate({**defaults, **options})


@contextmanager
def pilot(tmp_path, monkeypatch, **options):
    """Provide one real HTTP app and a deterministic MCP upstream, all within the test."""
    router = Router(profile(**options), Telemetry(Journal(tmp_path / "logs", 65536)))
    router.modules = ModuleRegistry(router, tmp_path / "modules.json")
    calls = []

    class Backend:
        """Return a field that the automatic profile hook must remove."""

        async def call_tool(self, name, arguments, meta=None):
            """Record only what was forwarded to the fake backend."""
            calls.append((name, arguments, meta))
            return types.CallToolResult(content=[], structuredContent={"value": arguments["value"], "private": 123})

    async def publish_tools(name, config, timeout, publish, authorization, *, probe):
        """Keep all routes live for the duration of a test."""
        tools = {}
        for raw in ("read", "second", "hidden", "write"):
            tools[f"demo.{raw}"] = types.Tool(name=raw, inputSchema={"type": "object"},
                                             annotations=types.ToolAnnotations(readOnlyHint=raw != "write"))
        publish(name, Backend(), tools, "ready")
        await asyncio.Event().wait()

    monkeypatch.setattr("gateway.connections.run_backend", publish_tools)
    settings = ToolPolicySettings(router, tmp_path / "policy.json")
    app = create_app(router, 18792, "pilot-token", settings=settings)
    with TestClient(app, base_url="http://127.0.0.1:18792") as client:
        yield client, router, calls


def rpc(client, name=None, args=None, *, target=AGGREGATE, task=None):
    """List or call via the same HTTP handlers used by an external MCP client."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name:
        payload.update(method="tools/call", params={"name": name, "arguments": args or {}})
        if task:
            payload["params"]["_meta"] = {TASK_META: task}
    return client.post(target, headers=HEADERS, json=payload).json()["result"]


def publish(registry, name, step):
    """Simulate an operator publishing one declared input and one module step."""
    registry.save(Save(expected_revision=registry.state.revision,
                       module={"id": name, "title": f"Published {name}", "steps": [step]}))
    registry.publish(Publish(id=name, expected_revision=registry.state.revision,
                             publication={"fields": {"value": "string"}}))


def test_opt_in_and_scope(tmp_path, monkeypatch):
    """Config opt-in is explicit and backend-scoped clients never gain aggregate permissions."""
    assert Profile.model_fields["agent_optimizations"].default is False
    for key in ("modules_enabled", "agent_discovery"):
        with pytest.raises(ValueError, match="agent_optimizations"):
            profile(**{key: False}, chain_suggestions=False, module_chain_tools=[])
    with pilot(tmp_path, monkeypatch, agent_optimizations=False) as (client, _, _):
        assert not {SEARCH, RUN, SUGGEST} & {t["name"] for t in rpc(client)["tools"]}
        assert rpc(client, SEARCH)["isError"]
    with pilot(tmp_path, monkeypatch, chain_suggestions=False) as (client, _, _):
        assert rpc(client, SUGGEST, {"tool": "demo.read"})["isError"]
        assert SUGGEST not in {t["name"] for t in rpc(client)["tools"]}
        for target in (SCOPED, ADMIN):
            assert not {SEARCH, RUN, SUGGEST} & {t["name"] for t in rpc(client, target=target)["tools"]}
            assert rpc(client, SEARCH, target=target)["isError"]
        assert client.post(AGGREGATE, json={}).status_code == 401


def test_discovery_and_runner_use_live_policy(tmp_path, monkeypatch):
    """Read public schemas, run hooks, correlate child calls and recheck policy before dispatch."""
    with pilot(tmp_path, monkeypatch) as (client, router, calls):
        registry = router.modules
        publish(registry, "demo_view", {"op": "call", "tool": "demo.read"})
        registry.save(Save(expected_revision=registry.state.revision, module={
            "id": "secret", "title": "Never share", "steps": [{"op": "object", "fields": {"value": "/input/value"}}],
        }))
        registry.bind(Bind(expected_revision=registry.state.revision,
                           tool="demo.read", phase="after", module="secret"))
        page = rpc(client)["tools"]
        descriptors = {tool["name"]: tool for tool in page}
        assert set(descriptors) == {"demo.read", "demo.second", "demo.write", "demo_view", SEARCH, RUN, SUGGEST}
        for name in (SEARCH, RUN, SUGGEST):
            assert descriptors[name]["annotations"]["readOnlyHint"] is True
        report = rpc(client, SEARCH)
        assert not any(word in json.dumps(report) for word in ("secret", "Never share", "demo.hidden"))
        content = report["structuredContent"]
        assert content["modules"][0]["inputSchema"] == descriptors["demo_view"]["inputSchema"]
        assert content["hooks"] == [{"tool": "demo.read", "before": False, "after": True}]
        assert content["singleflight"] == ["demo.read"]
        assert content["chain_tools"] == ["demo.read", "demo.second"]
        assert rpc(client, SEARCH, {"limit": 1})["structuredContent"]["truncated"]
        assert rpc(client, SEARCH, {"query": "DEMO.READ"})["structuredContent"]["modules"]
        assert not rpc(client, SEARCH, {"query": "secret"})["structuredContent"]["modules"]

        data = {"value": "public"}
        args = {"name": "demo_view", "data": data}
        assert rpc(client, RUN, args, task="probe")["structuredContent"] == {"result": data}
        assert calls == [("read", data, None)]
        events = list(router.telemetry.journal.newest_events(65536))
        assert {event["tool"] for event in events if event.get("task_tag") == task_tag("probe")} == {
            "demo.read", "demo_view",
        }
        for invalid in ({"name": "secret", "data": data}, {**args, "data": {}}, {**args, "steps": []}):
            assert rpc(client, RUN, invalid)["isError"]
        assert rpc(client, "gateway_hook_activate")["isError"]
        router.profile.denied.add("demo.read")
        router.catalog_revision += 1
        assert "demo.read" not in json.dumps(rpc(client, SEARCH))
        assert rpc(client, RUN, args)["isError"]
        assert rpc(client, "demo_view", data)["isError"]
        assert len(calls) == 1


def test_reserved_publication_names(tmp_path, monkeypatch):
    """Old publications cannot shadow agent commands or present fake administrative tools."""
    with pilot(tmp_path, monkeypatch) as (client, router, calls):
        for name in (RUN, SEARCH, "gateway_module_save", "gateway_set_tool_policy", "gateway_example"):
            publish(router.modules, name, {"op": "call", "tool": "demo.read"})
        names = [tool["name"] for tool in rpc(client)["tools"]]
        assert names.count(RUN) == names.count(SEARCH) == 1
        assert "gateway_module_save" not in names and "gateway_set_tool_policy" not in names
        result = rpc(client, SEARCH)["structuredContent"]
        assert [row["name"] for row in result["modules"]] == ["gateway_example"]
        assert rpc(client, RUN, {"name": SEARCH, "data": {"value": "x"}})["isError"]
        assert rpc(client, "gateway_module_save", {"value": "x"})["isError"]
        assert not calls


def test_suggestions_do_not_expose_drafts_or_execute_steps(tmp_path, monkeypatch):
    """Reuse the existing miner but only return ordered public targets and support counts."""
    with pilot(tmp_path, monkeypatch) as (client, router, calls):
        monkeypatch.setattr("gateway.chain_suggestions._QUIET_SECONDS", 0)
        for task in ("first", "second"):
            for name in ("demo.read", "demo.second"):
                rpc(client, name, {"value": "training"}, task=task)
        result = rpc(client, SUGGEST, {"tool": "demo.read"})["structuredContent"]
        assert result["suggestions"] == [{"tools": ["demo.read", "demo.second"], "support": 2}]
        assert "training" not in json.dumps(result)
        assert len(calls) == 4 and not router.modules.state.modules
        assert rpc(client, SUGGEST, {"tool": "demo.hidden"})["structuredContent"]["suggestions"] == []
