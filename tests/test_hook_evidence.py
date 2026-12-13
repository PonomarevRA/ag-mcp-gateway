"""Measure successful hook stages independently of upstream and singleflight outcomes."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from mcp import types

from gateway.module_registry import Bind, Module, ModuleRegistry, Save
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.telemetry import Journal, Telemetry


@pytest.fixture
def router(tmp_path):
    """Provide an isolated call journal and an upstream whose response can be projected."""
    profile = Profile.model_validate({
        "name": "local", "backends": {"test": {"transport": "stdio", "command": "fixture"}},
        "access_token_env": "TEST_TOKEN", "management_bridge": True, "modules_enabled": True,
        "singleflight": ["test.read"],
    })
    gateway = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    gateway.modules = ModuleRegistry(gateway, tmp_path / "modules.json")
    tool = types.Tool(name="read", inputSchema={"required": ["key"]},
                      annotations=types.ToolAnnotations(readOnlyHint=True))
    session = AsyncMock()
    session.call_tool.return_value = types.CallToolResult(
        content=[types.TextContent(type="text", text='{"key":"response-private"}')],
        structuredContent={"key": "response-private"},
    )
    gateway.routes["test.read"] = Route(tool, session)
    return gateway


def bind(router, phase, fields):
    """Attach the same projection to all callers of this fixture's read tool."""
    registry = router.modules
    module = Module.model_validate({"id": phase, "title": phase, "steps": [{"op": "object", "fields": fields}]})
    registry.save(Save(expected_revision=registry.state.revision, module=module))
    registry.bind(Bind(expected_revision=registry.state.revision, tool="test.read", phase=phase, module=phase))


def test_hook_journal_counts_each_call_even_when_joined(router):
    """The same upstream request can result from a changed input and an unchanged one."""
    bind(router, "before", {"key": "/input/key"})
    bind(router, "after", {"new": "/input/key"})

    async def concurrent_reads():
        """Queue both calls before the event loop starts the shared upstream task."""
        return await asyncio.gather(router.call("test.read", {"key": "request-private", "extra": 0}),
                                    router.call("test.read", {"key": "request-private"}))

    replies = asyncio.run(concurrent_reads())
    assert all(r.structuredContent == {"new": "response-private"} for r in replies)
    router.routes["test.read"].session.call_tool.assert_awaited_once()
    events = list(router.telemetry.journal.newest_events(65536))
    assert len(events) == 2 and "private" not in json.dumps(events)
    assert {(e["joined"], e["before_hook_changed"]) for e in events} == {(False, True), (True, False)}
    for event in events:
        assert event["before_hook_applied"] is True
        assert event["after_hook_applied"] is True
        assert event["after_hook_changed"] is True


def test_hook_journal_unchanged_response(router):
    """A successful identity transform is distinguishable from a skipped hook."""
    bind(router, "after", {"key": "/input/key"})
    assert not asyncio.run(router.call("test.read", {"key": "x"})).isError
    event = next(router.telemetry.journal.newest_events(65536))
    assert event["after_hook_applied"] is True and event["after_hook_changed"] is False
    assert "before_hook_applied" not in event and "before_hook_changed" not in event


@pytest.mark.parametrize("stage", ["none", "denied", "request", "response", "upstream"])
def test_failed_or_skipped_stages_are_never_reported_as_applied(router, stage):
    """Retain evidence of successful preparation even if dispatch or the final hook fails."""
    if stage != "none":
        bind(router, "before", {} if stage == "request" else {"key": "/input/key"})
        bind(router, "after", {"result": "/input/missing"})
    if stage == "denied":
        router.profile.denied.add("test.read")
    if stage == "upstream":
        router.routes["test.read"].session.call_tool.return_value.isError = True
    result = asyncio.run(router.call("test.read", {"key": "request-private"}))
    assert result.isError is (stage != "none")
    event = next(router.telemetry.journal.newest_events(65536))
    assert "private" not in json.dumps(event)
    assert "after_hook_applied" not in event and "after_hook_changed" not in event
    if stage in ("response", "upstream"):
        assert event["before_hook_applied"] is True and event["before_hook_changed"] is False
    else:
        assert "before_hook_applied" not in event and "before_hook_changed" not in event


def test_text_only_change_is_visible_but_raw_text_is_not_logged(router):
    """Unchanged structured data may still hide a replaced text payload."""
    bind(router, "after", {"key": "/input/key"})
    upstream = router.routes["test.read"].session.call_tool.return_value
    upstream.content[0].text = "raw-private"
    result = asyncio.run(router.call("test.read", {"key": "x"}))
    assert result.structuredContent == upstream.structuredContent
    assert result.content != upstream.content
    event = next(router.telemetry.journal.newest_events(65536))
    assert event["after_hook_changed"] is True and "private" not in json.dumps(event)


def test_evidence_does_not_accept_free_form_payloads(router):
    """Allow only booleans and known provenance labels in the optional journal fields."""
    router.telemetry.completed("test.read", "ok", 1, False, 4, 5, task_tag="a" * 32,
                               task_source="private", before_hook_changed="private", after_hook_changed=1)
    event = next(router.telemetry.journal.newest_events(65536))
    assert "private" not in json.dumps(event)
    assert "task_source" not in event and "before_hook_applied" not in event and "after_hook_applied" not in event
