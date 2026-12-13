"""Policy, evidence and race checks for the opt-in AG Design handoff."""

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import types
from pydantic import ValidationError

from gateway.connections import Connection
from gateway.design_reload import BACKEND, PROBE, DesignReload, UpdateRejected, _catalog, _identity
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry


def fixture_profile(command, *, name=BACKEND, **options):
    """Use a single local command with no environment or credential dependencies."""
    config = {"transport": "stdio", "command": str(command), **options}
    return Profile.model_validate({"name": "local", "backends": {name: config}})


def test_reload_requires_an_explicit_local_design_command(tmp_path):
    """Other integrations, Docker and relative paths cannot opt into the Design probe."""
    assert not fixture_profile("AgDesign").backends[BACKEND].design_hot_reload
    for command, name in [(tmp_path / "Design", "other"), ("Design", BACKEND), (tmp_path / "docker", BACKEND)]:
        with pytest.raises(ValidationError):
            fixture_profile(command, name=name, design_hot_reload=True)
    with pytest.raises(ValidationError):
        fixture_profile(tmp_path / "Design", design_hot_reload="true")


def test_probe_respects_denials_and_bound_hooks(tmp_path):
    """An internal readiness request must not sidestep a blocked or transformed tool."""
    profile = fixture_profile(tmp_path / "AgDesign", design_hot_reload=True)
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    assert router._design_policy() == 0
    profile.denied.add(PROBE)
    assert router._design_policy() is None
    profile.denied.clear()
    router.modules = SimpleNamespace(state=SimpleNamespace(bindings={PROBE: object()}))
    assert router._design_policy() is None


def descriptor(value):
    """Create one otherwise compatible descriptor with a typed constant."""
    return types.Tool(name="design_status", inputSchema={"type": "object", "properties": {"a": {"const": value}}})


@pytest.mark.parametrize("old,new", [(True, 1), (False, 0)])
def test_schema_diff_keeps_json_types_but_ignores_key_order(tmp_path, old, new):
    """Numeric and boolean constants have different JSON contracts despite Python equality."""
    reload = DesignReload(tmp_path / "Design", 1, lambda: 1)
    first = descriptor(old)
    original = _catalog({PROBE: first})
    first.inputSchema = dict(reversed(list(first.inputSchema.items())))
    reload._compare(original, _catalog({PROBE: first}))
    assert reload.diff is None
    with pytest.raises(UpdateRejected, match="catalog_changed"):
        reload._compare(original, _catalog({PROBE: descriptor(new)}))
    assert reload.diff == {"added": 0, "removed": 0, "changed": 1}


def status(build, *, instance="owner"):
    """Build the same envelope as the installed read-only Design diagnostic."""
    payload = {"application": BACKEND, "instanceId": instance, "version": "0.47.9",
               "mcpBridge": {"buildId": build, "version": "0.47.9"}}
    return types.CallToolResult(content=[], structuredContent=payload)


def worker(result):
    """Exercise the production worker lease accounting without creating processes."""
    session = SimpleNamespace(request_tool=AsyncMock(return_value=result))
    return Connection(asyncio.Event(), session=session, tools={PROBE: descriptor(True)})


@pytest.mark.parametrize("case,reason", [
    ("digest", "build_mismatch"), ("owner", "owner_changed"), ("no_build", "build_unverified"),
    ("file", "file_changed"), ("policy", "policy_changed"), ("blocked", "probe_blocked"),
    ("offline", "status_unavailable"), ("catalog", "policy_changed"),
])
def test_candidate_checks_are_fenced_before_publication(tmp_path, case, reason):
    """Reject invalid evidence, mid-check file or policy changes and release both leases."""
    path = tmp_path / "AgDesign"
    path.write_bytes(b"second")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    old = worker(status("a" * 64))
    new = worker(status(digest))
    revision = [4]
    reload = DesignReload(path, 1, lambda: revision[0])

    async def probe(*args):
        """Mutate only a single prerequisite after the old bridge has responded."""
        if case == "digest":
            return status("0" * 64)
        if case == "owner":
            return status(digest, instance="different")
        if case == "no_build":
            return status(None)
        if case == "file":
            path.write_bytes(b"third")
        if case == "policy":
            revision[0] += 1
        if case == "offline":
            raise TimeoutError
        if case == "catalog":
            new.tools = {PROBE: descriptor(False)}
        return status(digest)

    async def scenario():
        """Simulate a single validation transaction before the route is published."""
        plan = await reload.begin()
        new.session.request_tool.side_effect = probe
        if case == "blocked":
            revision[0] = None
        with pytest.raises(UpdateRejected, match=reason):
            await reload.check(old, new, plan)
        if case == "blocked":
            old.session.request_tool.assert_not_awaited()
            new.session.request_tool.assert_not_awaited()
        assert old.idle.is_set() and new.idle.is_set()
        assert old.requests == new.requests == 0
        assert reload.snapshot()["active_build"] is None

    asyncio.run(scenario())


def test_error_and_ambiguous_text_are_never_valid_identity():
    """Never use partial, duplicate, or explicitly failed evidence to authorize a handoff."""
    error = status("a" * 64)
    error.isError = True
    payload = status("b" * 64).structuredContent
    duplicate = '{"instanceId":"replaced",' + json.dumps(payload)[1:]
    text = types.TextContent(type="text", text=duplicate)
    for result in (error, types.CallToolResult(content=[text]), types.CallToolResult(content=[text, text])):
        with pytest.raises(UpdateRejected, match="status_unavailable"):
            _identity(result, allow_legacy=True)
