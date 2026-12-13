"""Verify automatic workflow attribution and simultaneous read sharing together."""

import asyncio
from time import time

import pytest
from mcp import types

from gateway import workflow_tags
from gateway.chain_suggestions import observed_chains
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.session_context import BRIDGE_SESSION_META, SESSION_META, TASK_META, task_tag
from gateway.telemetry import Journal, Telemetry

BRIDGE = {BRIDGE_SESSION_META: "1" * 32}
TRACE = {"traceparent": "00-" + "2" * 32 + "-" + "3" * 16 + "-01"}


class Reader:
    """Track only metadata reaching the backend and yield to concurrent requests."""

    def __init__(self):
        """Start with no forwarded requests."""
        self.calls = []

    async def call_tool(self, name, arguments, *, meta=None):
        """Echo structured inputs without relying on MCP network timing."""
        self.calls.append(meta)
        await asyncio.sleep(0)
        return types.CallToolResult(content=[], structuredContent=arguments)


def setup_router(tmp_path, *, enabled=True, production=False):
    """Provide one annotated chain and a read that lost its descriptor hint."""
    names = ["docs.list", "docs.search", "docs.unsafe"]
    profile = Profile.model_validate({
        "name": "demo", "access_token_env": "TEST_SECRET", "management_bridge": True,
        "modules_enabled": True, "chain_suggestions": enabled, "module_chain_tools": names,
        "environment": "production" if production else None,
        "backends": {"docs": {"transport": "stdio", "command": "unused"}}, "singleflight": names,
    })
    journal = Journal(tmp_path / "logs", 65536)
    router = Router(profile, Telemetry(journal))
    reader = Reader()
    for name in names:
        tool = types.Tool(name=name.split(".")[1], inputSchema={"type": "object"},
                          annotations=types.ToolAnnotations(readOnlyHint=name != "docs.unsafe"))
        router.routes[name] = Route(tool, reader)
    return router, reader, journal


def test_burst_boundary_and_capacity(monkeypatch):
    """Prefer no correlation under pressure over splitting a busy connection."""
    monkeypatch.setattr(workflow_tags, "_MAX_GROUPS", 1)
    groups = workflow_tags.WorkflowTags()
    bridge = "1" * 32
    first = groups.begin(bridge, "session", 0, explicit=False)
    assert groups.begin(bridge, "other", 60, explicit=False) is None
    assert groups.finish(first, 80) == "bridge"
    second = groups.begin(bridge, "session", 89, explicit=False)
    assert first.tag == second.tag
    groups.finish(second, 89)
    third = groups.begin(bridge, "session", 99, explicit=False)
    assert third.tag != first.tag
    groups.finish(third, 100)
    assert groups.begin(bridge, "other", 110, explicit=False) is not None


def test_two_independent_sequences(tmp_path):
    """Identical reads on separate bridges are eligible after the quiet interval."""
    router, reader, journal = setup_router(tmp_path)
    tools = ("docs.list", "docs.search")
    for identity in ("1", "2"):
        for name in tools:
            result = asyncio.run(router.call(name, {}, metadata={BRIDGE_SESSION_META: identity * 32}))
            assert not result.isError
    events = list(journal.newest_events(65536))
    assert {row["task_source"] for row in events} == {"bridge"}
    assert len({row["task_tag"] for row in events}) == 2
    assert all(row["task_tag"] != row["session_tag"] for row in events)
    assert reader.calls == [None] * 4
    assert observed_chains(journal, set(tools), tools[0], 1, time())[1] == 0
    counts, samples = observed_chains(journal, set(tools), tools[0], 1, time() + 11)
    assert samples == counts[tools] == 2
    busy = frozenset({events[0]["task_tag"]})
    assert observed_chains(journal, set(tools), tools[0], 1, time() + 11, busy)[1] == 1


def test_identity_precedence_and_no_raw_task_leak(tmp_path):
    """Respect caller IDs, reject invalid metadata and separate sessions and direct HTTP."""
    router, reader, journal = setup_router(tmp_path)
    for extra in ({}, {TASK_META: "private-attempt"}, {}, TRACE, {"traceparent": "broken"},
                  {SESSION_META: {"conversationId": "a"}}, {SESSION_META: {"conversationId": "b"}}):
        assert not asyncio.run(router.call("docs.list", {}, metadata={**BRIDGE, **extra})).isError
    assert not asyncio.run(router.call("docs.list", {})).isError
    for extra in ({TASK_META: ""}, {SESSION_META: {"conversationId": "a"}, BRIDGE_SESSION_META: "invalid"}):
        assert asyncio.run(router.call("docs.list", {}, metadata={**BRIDGE, **extra})).isError
    rows = list(reversed(list(journal.newest_events(65536))))
    assert rows[0]["task_tag"] != rows[2]["task_tag"]
    assert rows[1]["task_tag"] == task_tag("private-attempt") and "task_source" not in rows[1]
    assert rows[3]["trace_id"] == "2" * 32
    assert rows[5]["task_tag"] != rows[6]["task_tag"]
    assert all("task_tag" not in rows[i] for i in (3, 4, 7, 8, 9))
    assert "private-attempt" not in str(rows) and "1" * 32 not in str(rows)
    assert reader.calls == [None] * 8


@pytest.mark.parametrize("extra,expected", [
    ({}, 1), ({"progressToken": 1}, 1), ({"progressToken": "token"}, 1),
    ({"progressToken": False}, 2), ({"custom": 1}, 2), (TRACE, 2),
    ({TASK_META: "client"}, 2), ({SESSION_META: {"conversationId": "a"}}, 2),
])
def test_singleflight_does_not_depend_on_automatic_tags(tmp_path, extra, expected):
    """Only discarded local progress tokens may accompany a shared stdio read."""
    router, reader, journal = setup_router(tmp_path)

    async def scenario():
        """Overlap two readers on independent bridges."""
        await asyncio.gather(router.call("docs.list", {}, metadata=BRIDGE),
                             router.call("docs.list", {}, metadata={BRIDGE_SESSION_META: "2" * 32, **extra}))

    asyncio.run(scenario())
    assert len(reader.calls) == expected
    assert sum(row["joined"] for row in journal.newest_events(65536)) == 2 - expected
    if expected == 1:
        assert reader.calls == [None]


def test_simultaneous_and_long_chains_do_not_count(tmp_path):
    """Reject concurrent calls even below the clock tolerance and never mine overflow suffixes."""
    router, _, journal = setup_router(tmp_path)

    async def scenario():
        """Issue two concurrent reads and one six-call burst from a second bridge."""
        await asyncio.gather(router.call("docs.list", {}, metadata=BRIDGE),
                             router.call("docs.search", {}, metadata=BRIDGE))
        for _ in range(6):
            await router.call("docs.list", {}, metadata={BRIDGE_SESSION_META: "2" * 32})

    asyncio.run(scenario())
    rows = list(journal.newest_events(65536))
    assert len({row["task_tag"] for row in rows}) == 2
    assert [row["task_source"] for row in rows].count("overlap") == 2
    assert [row["task_source"] for row in rows].count("overflow") == 2
    assert observed_chains(journal, set(router.routes), "docs.list", 1, time() + 11)[1] == 0


def test_opt_in_required_and_read_only_checked(tmp_path):
    """Direct reads on production or chain-enabled profiles require live read-only annotations."""
    router, _, journal = setup_router(tmp_path, enabled=False)
    asyncio.run(router.call("docs.list", {}, metadata=BRIDGE))
    event = next(journal.newest_events(65536))
    assert "task_tag" not in event and "task_source" not in event
    for enabled in (True, False):
        router, _, _ = setup_router(tmp_path, enabled=enabled, production=not enabled)
        assert not router.singleflight_active("docs.unsafe", router.routes["docs.unsafe"])
