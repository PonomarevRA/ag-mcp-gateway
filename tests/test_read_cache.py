"""Verify isolated reuse and inspect journal evidence without real profile data."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import types
from pydantic import ValidationError

from gateway import read_cache
from gateway.policy_settings import PolicyChange, ToolPolicySettings
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.session_context import BRIDGE_SESSION_META, SESSION_META, TASK_META
from gateway.telemetry import DIAGNOSTIC_META, Journal, Telemetry

READ = "agmemory.memory_capabilities"
OTHER = "agmemory.knowledge_capabilities"
BRIDGE = {BRIDGE_SESSION_META: "3" * 32}
BASE = {"name": "local", "access_token_env": "TOKEN", "backends": {
    "agmemory": {"transport": "stdio", "command": "unused"},
}}


def capability(*, structured=False, knowledge=False):
    """Match the AgMemory v2 text envelope or its structured equivalent."""
    payload = {"SchemaVersion": "agmemory-agent-v2", "Data": {"Operations": ["private"]}, "Error": None}
    if knowledge:
        payload["Data"]["SchemaVersion"] = "agmemory-knowledge-v1"
    text = types.TextContent(type="text", text=json.dumps(payload))
    return types.CallToolResult(content=[text], structuredContent=payload if structured else None)


def setup(tmp_path, *, cache=True):
    """Publish two allowed tools and enable simultaneous sharing independently of cache."""
    settings = dict(BASE, singleflight=[READ, OTHER])
    if cache:
        settings["read_cache"] = [READ, OTHER]
    telemetry = Telemetry(Journal(tmp_path / "logs", 65536), with_history=True)
    router = Router(Profile.model_validate(settings), telemetry)
    for name in (READ, OTHER):
        tool = types.Tool(name=name.split(".")[1], inputSchema={"type": "object"},
                          annotations=types.ToolAnnotations(readOnlyHint=True))
        upstream = AsyncMock(return_value=capability(structured=name == OTHER, knowledge=name == OTHER))
        router.routes[name] = Route(tool, SimpleNamespace(call_tool=upstream))
    return router


def call(router, name=READ, *, args=None, metadata=BRIDGE, **kwargs):
    """Complete one sequential read as a client of this router."""
    return asyncio.run(router.call(name, args or {}, metadata=metadata, **kwargs))


@pytest.mark.parametrize("changes", [
    {"read_cache": [READ], "access_token_env": None},
    {"read_cache": [READ], "denied": [READ]},
    {"read_cache": [READ], "backends": {"agmemory": {"transport": "http", "url": "http://127.0.0.1:8754"}}},
    {"read_cache": ["agmemory.memory_remember"]},
    {"read_cache": ["code-atlas.describe_checkout_node"]},
    {"atlas_workflows": True},
    {"atlas_workflows": 1},
])
def test_cache_configuration_is_strict(changes):
    """Reject writes, revocable checkouts, unsupported profiles and missing prerequisites."""
    with pytest.raises(ValidationError):
        Profile.model_validate(BASE | changes)


@pytest.mark.parametrize("tool", [READ, OTHER])
def test_unmodified_cached_reply_and_fixed_expiry(tmp_path, monkeypatch, tool):
    """A hit has no shared mutable references, does not extend TTL or inflate latency."""
    router = setup(tmp_path)
    now = 100.0
    monkeypatch.setattr(read_cache, "monotonic", lambda: now)
    first = call(router, tool)
    expected = first.model_dump()
    first.content.clear()
    if first.structuredContent:
        first.structuredContent["Data"].clear()
    now += 9
    assert call(router, tool, metadata=BRIDGE | {"progressToken": 4}).model_dump() == expected
    now += 1
    assert not call(router, tool).isError
    telemetry = router.telemetry
    records = list(telemetry.journal.newest_events(65536))
    assert [r["cache_hit"] for r in records] == [False, True, False]
    assert all(not r["joined"] for r in records)
    assert all("singleflight_candidate" in r for r in (records[0], records[2]))
    assert "singleflight_candidate" not in records[1]
    assert "private" not in json.dumps(records)
    assert telemetry.total.cache_hits == 1 and telemetry.total.singleflight_candidates == 2
    assert telemetry.total.upstream == 2 and telemetry.total.received == 3
    assert telemetry.tool_latency(tool)[1] == len(telemetry.journal.recent_successes(65536, 10)) == 2


def test_cache_isolation_and_policy_updates(tmp_path):
    """Deny and re-allow, republishing, schema and bridge changes all force fresh reads."""
    router = setup(tmp_path)
    read = router.routes[READ]
    policies = ToolPolicySettings(router, tmp_path / "settings.json")
    assert not call(router).isError
    assert not call(router, metadata={BRIDGE_SESSION_META: "4" * 32}).isError
    assert not call(router, OTHER).isError
    assert read.session.call_tool.await_count == 2
    assert router.routes[OTHER].session.call_tool.await_count == 1
    policies.change(PolicyChange(tool=READ, policy="deny", expected_revision=0))
    assert call(router).isError
    policies.change(PolicyChange(tool=READ, policy="singleflight", expected_revision=1))
    assert not call(router).isError
    read.tool.inputSchema["title"] = "new schema"
    assert not call(router).isError
    router.routes[READ] = Route(read.tool, read.session)
    assert not call(router).isError
    assert read.session.call_tool.await_count == 5
    router.routes[READ] = Route(read.tool, read.session, worker=SimpleNamespace(live=False))
    assert call(router).isError
    assert router.telemetry.total.cache_hits == 0


@pytest.mark.parametrize("extra", [
    {TASK_META: "attempt"}, {SESSION_META: {"conversationId": "conversation"}},
    {"traceparent": "malformed"}, {"traceparent": "00-" + "2" * 32 + "-" + "3" * 16 + "-01"},
    {"progressToken": True}, {"extension": 7},
])
def test_contextual_calls_bypass_cache(tmp_path, extra):
    """Unknown and context-bearing reads neither populate nor consume cache entries."""
    router = setup(tmp_path)
    for metadata in [BRIDGE | extra, BRIDGE, BRIDGE | extra]:
        assert not call(router, metadata=metadata).isError
    assert router.telemetry.total.upstream == 3


@pytest.mark.parametrize("mode", ["disabled", "no_bridge", "arguments", "no_hint", "mock", "hook"])
def test_cache_requires_ordinary_read(tmp_path, mode):
    """Skip cache if no trusted read route, a hook, or an active test runner is present."""
    router = setup(tmp_path, cache=mode != "disabled")
    params = {}
    if mode == "no_bridge":
        params["metadata"] = None
    if mode == "arguments":
        params["args"] = {"x": 1}
    if mode == "no_hint":
        router.routes[READ].tool.annotations = None
    if mode == "mock":
        params["mock_trace"] = {}
    if mode == "hook":
        router.modules = SimpleNamespace(state=SimpleNamespace(bindings={READ: object()}),
                                         for_tool=lambda *args: (None, None, None))
    for _ in range(2):
        assert not call(router, **params).isError
    assert router.telemetry.total.upstream == 2
    assert all("cache_hit" not in r for r in router.telemetry.journal.newest_events(65536))


@pytest.mark.parametrize("mode", ["isError", "application_error", "conflict", "opaque", "oversize", "metadata"])
def test_cache_rejects_non_capability_responses(tmp_path, mode):
    """Refuse errors in either protocol layer, mixed content and unbounded values."""
    router = setup(tmp_path)
    response = capability()
    if mode == "isError":
        response.isError = True
    if mode == "application_error":
        response.content[0].text = response.content[0].text.replace("null", '"error"')
    if mode == "conflict":
        response.structuredContent = capability(structured=True).structuredContent
        response.content[0].text = "bad"
    if mode == "opaque":
        response.content[0].text = "{}"
    if mode == "oversize":
        response.content[0].text = response.content[0].text.replace("private", "a" * 20000)
    if mode == "metadata":
        response.meta = {"opaque": "client"}
    router.routes[READ].session.call_tool.return_value = response
    for _ in range(2):
        call(router)
    assert router.telemetry.total.upstream == 2


def test_cache_and_flight_separate_diagnostics(tmp_path):
    """Diagnostic reads share with each other only, never forwarding the local marker."""
    router = setup(tmp_path)
    diagnostic = BRIDGE | {DIAGNOSTIC_META: True}

    async def concurrent():
        """Queue two probes and an ordinary client at once."""
        return await asyncio.gather(*(router.call(READ, {}, metadata=m) for m in [diagnostic, diagnostic, BRIDGE]))

    assert all(not reply.isError for reply in asyncio.run(concurrent()))
    assert not call(router, metadata=diagnostic).isError
    assert not call(router).isError
    assert router.telemetry.total.upstream == 2
    assert router.telemetry.total.cache_hits == 2
    assert router.telemetry.total.merged == 1
    records = list(router.telemetry.journal.newest_events(65536))
    assert sum(bool(r.get("diagnostic")) for r in records) == 3
    assert router.telemetry.tool_latency(READ)[1] == 1
    assert all(c.kwargs["meta"] is None for c in router.routes[READ].session.call_tool.await_args_list)
    assert diagnostic[DIAGNOSTIC_META] is True


def test_inflight_read_cannot_repopulate_cache_after_revocation(tmp_path):
    """Keep the original request in flight across deny and re-allow of the same route."""
    router = setup(tmp_path)
    policies = ToolPolicySettings(router, tmp_path / "settings.json")
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_reply(*args, **kwargs):
        """Distinguish the old response from the fresh reply."""
        if not started.is_set():
            started.set()
            await release.wait()
            return capability()
        return capability(structured=True)

    async def race_policy():
        """A re-allowed client must neither join nor cache the obsolete flight."""
        router.routes[READ].session.call_tool.side_effect = delayed_reply
        old = asyncio.create_task(router.call(READ, {}, metadata=BRIDGE))
        await started.wait()
        policies.change(PolicyChange(tool=READ, policy="deny", expected_revision=0))
        policies.change(PolicyChange(tool=READ, policy="singleflight", expected_revision=1))
        fresh = await asyncio.wait_for(router.call(READ, {}, metadata=BRIDGE), timeout=1)
        assert fresh.structuredContent
        release.set()
        await old
        assert (await router.call(READ, {}, metadata=BRIDGE)).structuredContent

    asyncio.run(race_policy())
    assert router.telemetry.total.upstream == 2
    assert router.telemetry.total.merged == 0
    assert router.telemetry.total.cache_hits == 1


def test_cache_has_an_entry_budget(tmp_path, monkeypatch):
    """A bounded router evicts the oldest entry when a new bridge arrives."""
    router = setup(tmp_path)
    monkeypatch.setattr(read_cache, "_MAX_ENTRIES", 2)
    for bridge in ["1", "2", "3", "2", "1"]:
        call(router, metadata={BRIDGE_SESSION_META: bridge * 32})
    assert router.telemetry.total.cache_hits == 1
    assert router.telemetry.total.upstream == 4


def test_telemetry_filters_optimization_fields(tmp_path):
    """Persist only bounded measurements, known operation kinds and server hashes."""
    t = setup(tmp_path).telemetry
    t.completed("probe", "ok", 1, False, 2, 4, diagnostic=1, cache_hit=0, singleflight_candidate=1,
                optimization="private", projection_saved_bytes=True, catalog_version="private")
    record = next(t.journal.newest_events(65536))
    assert not {"diagnostic", "cache_hit", "singleflight_candidate", "optimization",
                "projection_saved_bytes", "catalog_version"}.intersection(record)
    t.completed("probe", "ok", 1, False, 2, 4, diagnostic=True,
                optimization="workflow", projection_saved_bytes=0, catalog_version="a" * 16)
    record = next(t.journal.newest_events(65536))
    assert record["diagnostic"] and record["catalog_version"] == "a" * 16
    assert record["optimization"] == "workflow" and record["projection_saved_bytes"] == 0


@pytest.mark.parametrize("invalid", ["text", "item", "blank", "schema", "type_mismatch"])
def test_cache_requires_consistent_capability_contract(tmp_path, invalid):
    """Repeat an invalid capability read and verify that both calls went upstream."""
    router = setup(tmp_path)
    backend = router.routes[OTHER].session.call_tool
    reply = backend.return_value
    data = reply.structuredContent["Data"]
    if invalid == "schema":
        data["SchemaVersion"] = "unknown"
    elif invalid == "type_mismatch":
        data["flag"] = True
    else:
        data["Operations"] = {"text": "bad", "item": [1], "blank": [" "]}[invalid]
    reply.content[0].text = json.dumps(reply.structuredContent)
    if invalid == "type_mismatch":
        data["flag"] = 1
    for _ in range(2):
        call(router, OTHER)
    assert backend.await_count == 2 and router.telemetry.total.cache_hits == 0
