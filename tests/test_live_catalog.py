"""Verify live profile registration, scope isolation and stale-catalog recovery."""

import asyncio
from collections import Counter
import json
import os

from mcp import types
import pytest
from starlette.testclient import TestClient

from gateway.catalog_updates import CATALOG_META, CatalogWatch
from gateway.desktop_profiles import profile_summary
from gateway.http_app import create_app
from gateway.policy_settings import ToolPolicySettings
from gateway.profile import Profile
from gateway.profile_additions import ProfileAdditions, request_apply
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry

TOKEN = "fixture-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
VERSION = "/api/catalog-revision/test/trial"
MCP = "/mcp/test/trial"
COMMAND = {"transport": "stdio", "command": "/fixture"}


def save(folder, *names, **changes):
    """Write a synthetic profile and return its normalized, revision-bound identifier."""
    profile = Profile.model_validate({"name": "trial", "environment": "test", "access_token_env": "TEST_TOKEN",
                                      "backends": {name: COMMAND for name in names}, **changes})
    (folder / "trial.json").write_text(profile.model_dump_json())
    return profile


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Run stateless HTTP, a private registration loop and synthetic transport workers."""
    starts = Counter()
    stopped = Counter()
    profile = save(tmp_path, "one")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    additions = ProfileAdditions(state, tmp_path, profile)
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    policy = state / "policy.json"
    policy.write_text(json.dumps({"overrides": {"two.secret": "deny"}}))
    settings = ToolPolicySettings(router, policy)

    async def backend(name, config, timeout, publish, authorization, *, probe):
        """Control discovery failures and a save race before the commit point."""
        starts[name] += 1
        try:
            if name == "bad":
                publish(name, None, {}, "connection-failed")
                return
            if name == "race":
                save(tmp_path, "one", "replacement")
            schema = "integer" if starts[name] >= 3 else "string"
            tools = {f"{name}.get": types.Tool(name="get", inputSchema={"type": "object"},
                                               outputSchema={"type": schema})}
            if name == "two":
                tools["two.secret"] = types.Tool(name="secret", inputSchema={"type": "object"})
            publish(name, object(), tools, "ready")
            await asyncio.Event().wait()
        finally:
            stopped[name] += 1

    monkeypatch.setattr("gateway.connections.run_backend", backend)
    app = create_app(router, 18793, TOKEN, settings=settings, additions=additions)

    def apply(*names, **changes):
        """Request the saved revision through the same local IPC as desktop save."""
        current = save(tmp_path, *names, **changes)
        return request_apply(state, profile_summary(current)["revision"])

    with TestClient(app, base_url="http://127.0.0.1:18793") as client:
        yield client, router, apply, starts, stopped
    assert not (state / "add.ready").exists()


def rpc(client, path, method="tools/list", **params):
    """Read the result of one authenticated JSON-RPC call."""
    return client.post(path, headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                   "params": params}).json()["result"]


def test_registration_scope_and_policy(live):
    """A new route is immediately scoped, deny-aware and invisible to other scopes."""
    client, router, apply, starts, _ = live
    assert client.get(VERSION).status_code == 401
    assert client.get(VERSION + "?backend=two", headers=HEADERS).status_code == 404
    assert client.post(MCP + "/two", headers=HEADERS).status_code == 404
    original = client.get(VERSION, headers=HEADERS).json()
    scoped = client.get(VERSION + "?backend=one", headers=HEADERS).json()
    assert apply("one", "two") == "active"
    assert apply("one", "two") == "active"
    assert starts == {"one": 1, "two": 1}
    current = client.get(VERSION, headers=HEADERS).json()
    assert original != current
    assert scoped == client.get(VERSION + "?backend=one", headers=HEADERS).json()
    page = rpc(client, MCP, _meta={CATALOG_META: True})
    assert page["_meta"][CATALOG_META] == current["version"]
    assert {t["name"] for t in page["tools"]} == {"one.get", "two.get"}
    assert [t["name"] for t in rpc(client, MCP + "/two")["tools"]] == ["get"]
    denied = rpc(client, MCP + "/two", "tools/call", name="secret")
    assert denied["isError"] and "disabled" in denied["content"][0]["text"] and "structuredContent" not in denied
    missing = rpc(client, MCP + "/two", "tools/call", name="gone")
    assert missing["structuredContent"]["action"] == "refresh_tools"
    assert "reconnect only" in missing["content"][0]["text"]
    assert router.statuses["two"] == "ready"


def test_invalid_batch_and_races_keep_live_routes(live):
    """Do not publish partial discoveries, stale saves or destructive profile changes."""
    client, router, apply, starts, stopped = live
    before = client.get(VERSION, headers=HEADERS).json()
    assert apply("one", "two", "bad") == "connection_failed"
    assert stopped["two"] == 1
    assert apply("one", "race") == "profile_changed"
    assert stopped["race"] == 1
    assert apply("replacement") == "restart_required"
    assert apply("one", "other", listen_port=18888) == "restart_required"
    assert starts["one"] == 1 and not stopped["one"] and not starts["other"]
    assert set(router.connections.active) == {"one"}
    assert client.get(VERSION, headers=HEADERS).json() == before
    assert apply("one", "two") == "active"


def test_schema_change_but_not_identical_reconnect_updates_version(live):
    """Identical reconnects are silent, while schema-only edits require a fresh list."""
    client, router, _, _, _ = live
    before = client.get(VERSION, headers=HEADERS).json()
    assert client.portal.call(router.connections.reconnect, "one")
    assert before == client.get(VERSION, headers=HEADERS).json()
    assert client.portal.call(router.connections.reconnect, "one")
    assert before != client.get(VERSION, headers=HEADERS).json()


def test_legacy_daemon_does_not_start_polling(tmp_path):
    """Missing activation markers or response extensions preserve legacy behavior."""
    assert request_apply(tmp_path, "a" * 64) == "offline"
    watch = CatalogWatch(None, "http://127.0.0.1:18793", "trial", None)
    watch.observe(types.ListToolsResult(tools=[]), None)
    assert watch.task is None
    result = types.CallToolResult(content=[], _meta={"upstream": True})
    assert watch.annotate(result).meta == {"upstream": True}


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and permission bits")
def test_shared_writable_state_cannot_request_additions(tmp_path):
    """A marker in a group-writable directory cannot activate a local executable."""
    (tmp_path / "add.ready").write_text("stale")
    tmp_path.chmod(0o770)
    assert request_apply(tmp_path, "a" * 64) == "offline"
    assert not (tmp_path / "add.request").exists()


def test_design_probe_waits_for_required_catalogs(tmp_path, monkeypatch):
    """Another required server publishing mid-probe used to invalidate the initial policy revision."""
    profile = Profile.model_validate({"name": "trial", "backends": {
        "ag-design": {**COMMAND, "design_hot_reload": True}, "neighbor": COMMAND,
    }})
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    observed = []

    async def watch(self, connections):
        """Record the exact connection states at the first monitor tick."""
        await connections.active["ag-design"].ready.wait()
        observed.append(router.statuses.copy())

    async def backend(name, config, timeout, publish, authorization, *, probe):
        """Complete neighbor discovery only after Design has had a chance to start polling."""
        if name == "neighbor":
            await router.connections.active["ag-design"].ready.wait()
            await asyncio.sleep(0)
        publish(name, object(), {}, "ready")
        await asyncio.Event().wait()

    async def scenario():
        """Enter and exit the real router lifetime around the monitored startup."""
        async with router.running():
            await asyncio.sleep(0)
            assert observed == [{"ag-design": "ready", "neighbor": "ready"}]

    monkeypatch.setattr("gateway.connections.run_backend", backend)
    monkeypatch.setattr("gateway.design_reload.DesignReload.watch", watch)
    asyncio.run(scenario())
